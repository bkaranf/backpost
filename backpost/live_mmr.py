"""Live ranked MMR tracker for the pregame overlay.

Counts each finished ranked match immediately at match end using the newest clean single-match solo step in that
playlist (9 without one), and corrects the running total from solo single-playlist Matchmaking queue lines
tailed from Rocket League's open Launch.log in memory, off the live and overlay threads. On startup or engine
restart during an open Rocket League run, seeds finished ranked matches of this run and any proved pre-session
baseline read-only from backpost.db on the reader thread. No database writes, no network calls, no sign-in.

Matches left early without a known result count 0 until Rocket League logs a new MMR, so they can be off by
more than 1 until then.

Secrets: Launch.log holds a sign-in exchange code in its head and join tokens later. Raw bytes without the
`Matchmaking:` marker (except the line-1 `Log: Log file open,` timestamp) are skipped before decoding, and no raw
line or log head is kept, returned, or logged.
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from backpost import launchlog, live, logutil

RANKED_PLAYLISTS = frozenset({10, 11, 13})  # Ranked 1v1, 2v2, 3v3
DEFAULT_STEP = 9
STEP_MIN = 5
STEP_MAX = 18
QUEUE_TIME_SKEW_S = 10.0  # Absorbs minor ordering/clock jitter between MatchEnded and StartMatchmaking
_MAX_CLOCK_SKEW_S = 7200.0  # Ignore queue UTC timestamps when a synthetic fixture uses another clock/day
_LOG_OPEN_SLACK_S = 60.0  # Absorbs launch delay and second truncation between RL start and Launch.log header
_PRIOR_HALF_MATCH_MMR = 4.5  # Half a standard match: reject a stored baseline shifted by hidden matches
_QUEUE_HISTORY_MAX = 64
_MM_BYTES = b"Matchmaking:"
_LOG_OPEN_BYTES = b"Log: Log file open,"
_DEFAULT_POLL_S = 0.25
_DEFAULT_IDLE_S = 1.0


def mmr_int(raw: float) -> int:
    """In-game rounded MMR from a Launch.log raw value, matching the match page (round(value * 20 + 100))."""
    return round(raw * 20 + 100)


def _parse_utc_epoch(text: str) -> float | None:
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        logutil.warn("live_mmr", ValueError("malformed queue timestamp"), "queue timestamp", once="live-mmr-queue-ts")
        return None


def _parse_log_open_local(text: str) -> float | None:
    m = launchlog._OPEN.match(text.strip().lstrip("\ufeff"))
    if not m:
        return None
    day, month, year, hh, mm, ss = (int(x) for x in m.groups())
    try:
        return datetime(year, month, day, hh, mm, ss).astimezone().timestamp()
    except (ValueError, OverflowError, OSError) as exc:
        logutil.warn("live_mmr", type(exc)("malformed log open timestamp"), "log open timestamp", once="live-mmr-open-ts")
        return None


def _stored_epoch(value) -> float | None:
    from backpost import timeutil
    when = timeutil.parse_stored(value)
    return when.timestamp() if when is not None else None


@dataclass(frozen=True)
class _QueueRecord:
    """Numeric-only parsed queue start (never holds raw text)."""
    playlists: tuple[int, ...]
    playlist: int | None
    raw_mmr: float | None
    mmr: int | None
    solo: bool
    queued_at: float | None = None
    log_seconds: float | None = None


@dataclass(frozen=True)
class _SeedMatch:
    """One finished match of the open Rocket League run loaded read-only from backpost.db."""
    guid: str
    playlist: int | None
    sign: int        # +1 win, -1 loss, 0 unknown (no_contest is skipped)
    started_at: float
    ended_at: float
    owner_id: str | None


@dataclass(frozen=True)
class _DbSeed:
    """Read-only startup snapshot for the current Rocket League run."""
    run_start: float | None = None
    matches: tuple[_SeedMatch, ...] = ()
    prior_baselines: dict[tuple[str | None, int], float] = field(default_factory=dict)


def _date_prefix_days_before(epoch: float, days: float) -> str:
    dt = datetime.fromtimestamp(epoch - days * 86400.0, timezone.utc)
    return dt.strftime("%Y-%m-%d")


def _is_db_no_contest(con: sqlite3.Connection, raw_guid: str, norm_guid: str) -> bool:
    guids = {raw_guid, norm_guid} - {""}
    if not guids:
        return False
    marks = ",".join("?" * len(guids))
    for (data_text,) in con.execute(
        f"SELECT data FROM live_events WHERE match_guid IN ({marks}) AND event = 'MatchEnded'",
        tuple(guids),
    ):
        try:
            payload = json.loads(data_text)
        except (TypeError, ValueError) as exc:
            logutil.warn("live_mmr", exc, "match end event json", once="live-mmr-db-json")
            continue
        if live.is_no_contest(payload):
            return True
    return False


def _seed_left_while_ahead(
    con: sqlite3.Connection,
    raw_guid: str,
    norm_guid: str,
    owner_ids: set[str],
) -> bool:
    """True when live_events show the live path counted this win row as unknown (left ahead with no MatchEnded)."""
    guids = {raw_guid, norm_guid} - {""}
    if not guids or not owner_ids:
        return False
    marks = ",".join("?" * len(guids))
    ev_kinds = {
        ev for (ev,) in con.execute(
            f"SELECT DISTINCT event FROM live_events WHERE match_guid IN ({marks}) "
            "AND event IN ('MatchEnded', 'PlayerLeft')",
            tuple(guids),
        )
    }
    if "MatchEnded" in ev_kinds or "PlayerLeft" not in ev_kinds:
        return False
    st = live.LiveState(owner_ids=owner_ids)
    for received, event, data_text in con.execute(
        f"SELECT {live._RECEIVED_EPOCH}, event, data FROM live_events WHERE match_guid IN ({marks}) "
        f"AND COALESCE(source, 'stats_api') = 'stats_api' AND event NOT LIKE 'Backpost%' "
        f"AND {live._RECEIVED_EPOCH} IS NOT NULL ORDER BY 1, rowid",
        tuple(guids),
    ):
        try:
            payload = json.loads(data_text)
        except (TypeError, ValueError) as exc:
            logutil.warn("live_mmr", exc, "match event json", once="live-mmr-db-json")
            continue
        if isinstance(payload, dict):
            t = float(received)
            st.feed({"Event": event, "Data": payload}, t, t)
    return bool(st.abandoned and st.owner_left_t is not None)


def _load_prior_baselines(
    con: sqlite3.Connection,
    owner_ids: set[str],
    run_start: float,
) -> dict[tuple[str | None, int], float]:
    """Proved pre-session MMR per (account_lower, playlist) before run_start via session_data._proved_before."""
    if not owner_ids:
        return {}
    from backpost import session_data
    start_local = datetime.fromtimestamp(run_start, timezone.utc).astimezone()
    out: dict[tuple[str | None, int], float] = {}
    for acct in owner_ids:
        history = session_data._RankHistory(con, account_id=acct)
        cutoff = history.season_cutoff(start_local, through=start_local)
        acct_low = acct.lower()
        for pid in RANKED_PLAYLISTS:
            val = session_data._proved_before(con, pid, start_local, since=cutoff, _history=history)
            if val is not None:
                out[(acct_low, pid)] = float(val)
    return out


def _read_db_seed(
    db_path: Path,
    owner_ids: set[str],
    log_open: float | None,
    log_open_is_utc: bool,
    now: float,
) -> _DbSeed | None:
    """Read finished matches of the open Rocket League run and proved pre-session MMR read-only from backpost.db.

    Returns None on a transient SQLite or I/O error so the caller retries on the next poll.
    """
    if not str(db_path) or str(db_path) == ":memory:" or not db_path.is_file():
        return _DbSeed()
    from backpost import db
    from backpost.backup import readonly_uri
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(readonly_uri(db_path), uri=True, timeout=2.0)
        ver_row = con.execute("PRAGMA user_version").fetchone()
        if not ver_row or int(ver_row[0]) < db.SCHEMA_VERSION:
            return _DbSeed()
        session_start: float | None = None
        last_closed_end: float | None = None
        row = con.execute(
            "SELECT id, started_at FROM rl_sessions WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is not None:
            session_start = _stored_epoch(row[1])
        else:
            closed = con.execute(
                "SELECT ended_at FROM rl_sessions WHERE ended_at IS NOT NULL ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if closed is not None:
                last_closed_end = _stored_epoch(closed[0])

        usable_log_open = log_open if (
            log_open is not None and (log_open_is_utc or log_open <= now + _LOG_OPEN_SLACK_S)
        ) else None

        run_start: float | None = None
        if session_start is not None:
            if usable_log_open is not None:
                run_start = max(session_start, usable_log_open - _LOG_OPEN_SLACK_S)
            else:
                run_start = session_start
        elif usable_log_open is not None:
            if last_closed_end is not None and last_closed_end > usable_log_open + _LOG_OPEN_SLACK_S:
                return _DbSeed()
            run_start = usable_log_open - _LOG_OPEN_SLACK_S
            if last_closed_end is not None and last_closed_end > run_start:
                run_start = last_closed_end

        if run_start is None:
            return _DbSeed()

        seeded: list[tuple[float, int, _SeedMatch]] = []
        date_lo = _date_prefix_days_before(run_start, 2.0)
        for row_id, raw_guid, ended, pl, outcome, acct, end_reason, started in con.execute(
            "SELECT id, match_guid, ended_at, playlist, outcome, player_id, end_reason, started_at "
            "FROM matches WHERE ended_at IS NOT NULL AND ended_at >= ? ORDER BY id",
            (date_lo,),
        ).fetchall():
            ended_ts = _stored_epoch(ended)
            if ended_ts is None or ended_ts < run_start:
                continue
            norm = live.normalize_guid(raw_guid)
            if not norm:
                continue
            pl_int = int(pl) if isinstance(pl, int) and not isinstance(pl, bool) else None
            if outcome == "win":
                if pl_int in RANKED_PLAYLISTS and _seed_left_while_ahead(con, str(raw_guid or ""), norm, owner_ids):
                    sign = 0
                else:
                    sign = 1
            elif outcome == "loss":
                sign = -1
            else:
                if (
                    pl_int in RANKED_PLAYLISTS
                    and end_reason is None
                    and _is_db_no_contest(con, str(raw_guid or ""), norm)
                ):
                    continue
                sign = 0
            started_ts = _stored_epoch(started)
            if started_ts is None or started_ts > ended_ts:
                started_ts = ended_ts
            owner_id = str(acct) if acct else None
            seeded.append((
                ended_ts,
                int(row_id),
                _SeedMatch(
                    guid=norm,
                    playlist=pl_int,
                    sign=sign,
                    started_at=started_ts,
                    ended_at=ended_ts,
                    owner_id=owner_id,
                ),
            ))
        seeded.sort(key=lambda item: (item[0], item[1]))
        prior = _load_prior_baselines(con, owner_ids, run_start)
        return _DbSeed(
            run_start=run_start,
            matches=tuple(item[2] for item in seeded),
            prior_baselines=prior,
        )
    except (sqlite3.Error, OSError) as exc:
        logutil.warn("live_mmr", exc, "session seed read", once="live-mmr-db-seed")
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error as exc:
                logutil.warn("live_mmr", exc, "session seed close", once="live-mmr-db-close")


@dataclass(frozen=True)
class _OpenMatch:
    """One finished ranked match not yet confirmed by a new solo Launch.log MMR."""
    guid: str
    sign: int        # +1 win, -1 loss, 0 unknown (no_contest is not added)
    exact: float     # sign * exact step when the match ended (0.0 when unknown)
    solo_queue: bool
    started_at: float = 0.0
    ended_at: float = 0.0

    @property
    def counted(self) -> int:
        return round(self.exact)


@dataclass
class _PlaylistState:
    """Per-playlist ranked session MMR state for one Rocket League run."""
    anchor_mmr: int | None = None
    anchor_raw: float | None = None
    anchor_at: float | None = None  # Queue UTC epoch of the newest solo line whose raw MMR changed
    step: float = float(DEFAULT_STEP)
    open: list[_OpenMatch] = field(default_factory=list)
    # Candidate (covered_count, baseline_mmr) pairs consistent with observed solo MMR readings so far.
    hypotheses: set[tuple[int, int]] = field(default_factory=set)
    run_counted: float = 0.0
    catchup_unsettled: bool = False
    # One unmatched solo MMR update polled before a match end: (delta_f, queued_at, solo_ok, learn_step).
    early_credit: tuple[float, float | None, bool, bool] | None = None

    def _display_hypothesis(self) -> tuple[int, int] | None:
        if not self.hypotheses:
            return None
        if len(self.hypotheses) == 1 or self.anchor_raw is None:
            return max(self.hypotheses, key=lambda h: (h[0], h[1]))
        anchor_f = self.anchor_raw * 20 + 100
        return max(
            self.hypotheses,
            key=lambda h: (
                h[0],
                -abs((anchor_f - h[1]) + sum(m.exact for m in self.open[h[0]:]) - self.run_counted),
            ),
        )

    def total(self) -> int:
        if self.anchor_raw is None or not self.hypotheses:
            return round(sum(m.exact for m in self.open))
        covered, baseline = self._display_hypothesis()
        # Round only the shown total so a fractional step neither drifts over wins nor leaves +1 on roundtrip.
        return round(self.anchor_raw * 20 + 100 + sum(m.exact for m in self.open[covered:])) - baseline

    def trim(self) -> None:
        if not self.hypotheses:
            return
        common = min(c for c, _ in self.hypotheses)
        if common > 0:
            self.open = self.open[common:]
            self.hypotheses = {(c - common, b) for c, b in self.hypotheses}


def _file_identity(st: os.stat_result) -> tuple[int, int]:
    """Stable identity of the open Launch.log file to detect rotation on Rocket League restart."""
    if st.st_ino:
        return (int(st.st_dev), int(st.st_ino))
    return (int(st.st_dev), int(getattr(st, "st_ctime_ns", 0)))


class _LogTail:
    """Byte-offset tail of Launch.log owned exclusively by the reader thread.

    Skips non-Matchmaking lines in raw bytes before decoding, leaves incomplete lines unread until newline,
    and commits its cursor only after a read succeeds so a transient fault loses no lines.
    """

    def __init__(self, path_fn):
        self._path_fn = path_fn
        self._file_id: tuple[int, int] | None = None
        self._offset: int = 0
        self._pre: tuple[float, float] | None = None
        self._post: tuple[float, float] | None = None
        self._open_local_epoch: float | None = None
        self._open_utc_epoch: float | None = None

    def reset(self) -> None:
        self._file_id = None
        self._offset = 0
        self._pre = None
        self._post = None
        self._open_local_epoch = None
        self._open_utc_epoch = None

    def open_epoch(self, records: list[_QueueRecord]) -> tuple[float | None, bool]:
        """Run open epoch as (epoch, is_utc): exact UTC from a queue line when present, else line-1 local time."""
        if self._open_utc_epoch is not None:
            return self._open_utc_epoch, True
        for rec in records:
            if rec.queued_at is not None and rec.log_seconds is not None:
                return rec.queued_at - rec.log_seconds, True
        if self._open_local_epoch is not None:
            return self._open_local_epoch, False
        return None, False

    @staticmethod
    def _near(slot: tuple[float, float] | None, seconds: float) -> float | None:
        if slot is None:
            return None
        return slot[1] if 0.0 <= seconds - slot[0] <= launchlog.BLOCK_WINDOW_S else None

    def _parse_mm_line(
        self,
        text: str,
        pre_slot: tuple[float, float] | None,
        post_slot: tuple[float, float] | None,
    ) -> tuple[_QueueRecord | None, tuple[float, float] | None, tuple[float, float] | None]:
        m = launchlog._LINE.match(text)
        if not m or m.group(2) != "Matchmaking":
            return None, pre_slot, post_slot
        try:
            seconds = float(m.group(1))
        except ValueError:
            logutil.warn("live_mmr", ValueError("malformed log seconds"), "log timestamp", once="live-mmr-log-ts")
            return None, pre_slot, post_slot
        msg = m.group(3)
        if (v := launchlog._PRE.match(msg)) is not None:
            val = float(v.group(1))
            if math.isfinite(val):
                pre_slot = (seconds, val)
            return None, pre_slot, post_slot
        if (v := launchlog._POST.match(msg)) is not None:
            val = float(v.group(1))
            if math.isfinite(val):
                post_slot = (seconds, val)
            return None, pre_slot, post_slot
        if (v := launchlog._QUEUE.match(msg)) is None:
            return None, pre_slot, post_slot

        pre = self._near(pre_slot, seconds)
        post = self._near(post_slot, seconds)
        pre_slot = None
        post_slot = None

        queued_at = _parse_utc_epoch(v.group(1))
        playlists = tuple(int(p) for p in re.split(r"\s*,\s*", v.group(3).strip()))
        stub = launchlog.QueueStart(
            log_key="",
            log_file="",
            line_no=0,
            log_seconds=seconds,
            queued_at="",
            regions=(),
            playlists=playlists,
            pre_divide_mmr=pre,
            post_divide_mmr=post,
            party_leader_tier=None,
            raw_line=None,
        )
        rows = launchlog.queue_row(stub)
        single_ranked = bool(rows) and rows[0]["playlist"] in RANKED_PLAYLISTS
        solo = (
            single_ranked
            and pre is not None
            and post is not None
            and math.isfinite(pre)
            and pre == post
        )
        playlist = rows[0]["playlist"] if single_ranked else None
        raw_mmr = float(post) if (solo and post is not None) else None
        mmr = mmr_int(post) if (solo and post is not None) else None
        return _QueueRecord(
            playlists=playlists,
            playlist=playlist,
            raw_mmr=raw_mmr,
            mmr=mmr,
            solo=solo,
            queued_at=queued_at,
            log_seconds=seconds,
        ), pre_slot, post_slot

    def read_new(self) -> tuple[bool, list[_QueueRecord]]:
        """Return (rotated, new_queue_records). Raises OSError on unreadable file without advancing state."""
        path = Path(self._path_fn())
        if not path.is_file():
            return False, []
        file_id, offset, pre_slot, post_slot = self._file_id, self._offset, self._pre, self._post
        open_local, open_utc = self._open_local_epoch, self._open_utc_epoch
        records: list[_QueueRecord] = []
        rotated = False
        with launchlog._open_shared(path) as fh:
            # fstat on the open handle avoids Windows NTFS directory-entry size caching on actively written logs.
            st = os.fstat(fh.fileno())
            ident = _file_identity(st)
            if file_id is not None and (ident != file_id or st.st_size < offset):
                file_id, offset, pre_slot, post_slot, open_local, open_utc = None, 0, None, None, None, None
                rotated = True
            file_id = ident
            if st.st_size != offset:
                fh.seek(offset)
                while True:
                    pos = fh.tell()
                    raw = fh.readline()
                    if not raw:
                        break
                    if not raw.endswith(b"\n"):
                        # Cut line still being written by Rocket League: leave cursor before it for the next poll.
                        offset = pos
                        break
                    offset = fh.tell()
                    if pos == 0 and _LOG_OPEN_BYTES in raw:
                        head_text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                        open_local = _parse_log_open_local(head_text)
                        continue
                    # Skip every non-Matchmaking line in raw bytes so the log head (auth code) and tokens are never decoded.
                    if _MM_BYTES not in raw:
                        continue
                    text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    try:
                        rec, pre_slot, post_slot = self._parse_mm_line(text, pre_slot, post_slot)
                    except (ValueError, OverflowError) as exc:
                        logutil.warn(
                            "live_mmr",
                            type(exc)("malformed matchmaking number"),
                            "matchmaking line",
                            once="live-mmr-line",
                        )
                        continue
                    if rec is not None:
                        if open_utc is None and rec.queued_at is not None and rec.log_seconds is not None:
                            open_utc = rec.queued_at - rec.log_seconds
                        records.append(rec)
        self._file_id, self._offset, self._pre, self._post = file_id, offset, pre_slot, post_slot
        self._open_local_epoch, self._open_utc_epoch = open_local, open_utc
        return rotated, records


class LiveMmrTracker:
    """In-memory ranked MMR state for one Rocket League run.

    Rules:
    - Ranked 1v1 (10), 2v2 (11), 3v3 (13) only.
    - Confirmed owner account only (matches in this run name one configured owner account and no foreign account ran).
    - Shows before every ranked match: ±0 before the first match and when wins and losses cancel.
    - At each finished ranked match, Backpost counts +step (win) or -step (loss) immediately using the newest clean
      single-match solo step in that playlist (DEFAULT_STEP=9 without one). No-contest counts 0. An unknown result
      (owner left an undecided match early or lost match without an end event) counts 0 without guessing and records
      an open unknown match so the next solo log update settles it.
    - Solo single-playlist queues (Pre-divide == Post-divide, single ranked playlist) supply the baseline, step size,
      and corrections. Party and multi-playlist queues never supply a baseline, step size, or correction, and never
      hide the counted total; the next solo queue covers all matches played so far (solo and party).
    - A repeated exact raw MMR never erases counted open matches. A new raw MMR advances the set of feasible
      (covered_count, baseline) hypotheses capped by queue time, preserving tied prefixes until later readings
      disambiguate them so matches are neither dropped nor double-counted.
    - A Launch.log read fault logs once and preserves the cursor while counted results keep showing; the next clean
      read reconciles from the saved cursor.
    """

    def __init__(self, owner_ids=(), log_path: Path | str | None = None, *,
                 db_path: Path | str | None = None, clock=time.time):
        self.owner_ids = {str(x) for x in owner_ids if str(x)}
        self._log_path_override = None if log_path is None else Path(log_path)
        self._db_path = None if db_path is None else Path(db_path)
        self._clock = clock
        self._lock = threading.Lock()
        self._tail = _LogTail(self._resolve_log_path)
        self._reset_session_unlocked()

    def _resolve_log_path(self) -> Path:
        if self._log_path_override is not None:
            return self._log_path_override
        from backpost import psynet
        return psynet.launch_log()

    def _reset_session_unlocked(self) -> None:
        self._playlists: dict[int, _PlaylistState] = {}
        self._last_queue_solo_pid: int | None = None
        self._queue_times: list[tuple[float, int | None]] = []
        self._match_start: dict[str, tuple[float, int | None]] = {}
        self._account_seen: str | None = None
        self._foreign_run: bool = False
        self._seen_any_poll: bool = False
        self._db_seeded_initial: bool = False
        self._db_seeded_with_log: bool = False
        self._db_matches_seeded: bool = False
        self._fault_seeded_guids: set[str] = set()
        self._live_ended_guids: set[str] = set()
        self._pending_records: list[_QueueRecord] = []
        self._prior_baselines: dict[tuple[str | None, int], float] = {}

    def _state_unlocked(self, playlist: int) -> _PlaylistState:
        st = self._playlists.get(playlist)
        if st is None:
            st = _PlaylistState()
            self._playlists[playlist] = st
        return st

    def _account_trusted_unlocked(self) -> bool:
        return bool(self.owner_ids) and not self._foreign_run and self._account_seen is not None

    def _note_account_unlocked(self, owner_id: str | None) -> None:
        if not owner_id:
            return
        oid = str(owner_id)
        if oid not in self.owner_ids:
            self._foreign_run = True
        elif self._account_seen is None:
            self._account_seen = oid
        elif self._account_seen != oid:
            self._foreign_run = True

    def rl_closed(self) -> None:
        self._tail.reset()
        with self._lock:
            self._reset_session_unlocked()

    def has_baseline(self, playlist: int) -> bool:
        with self._lock:
            st = self._playlists.get(playlist)
            return self._seen_any_poll and st is not None and st.anchor_mmr is not None

    def on_match_start(self, guid: str, owner_id: str | None = None, *, at: float | None = None) -> None:
        """A match has started (or updated its owner)."""
        norm = live.normalize_guid(guid)
        if not norm:
            return
        now = float(self._clock()) if at is None else float(at)
        with self._lock:
            self._note_account_unlocked(owner_id)
            if norm not in self._match_start:
                self._match_start = {norm: (now, self._last_queue_solo_pid)}
            # Rejoining a match after an earlier MatchDestroyed removes its premature open entry.
            for st in self._playlists.values():
                if any(m.guid == norm for m in st.open):
                    self._remove_open_guid_unlocked(st, norm)

    @staticmethod
    def _remove_open_guid_unlocked(st: _PlaylistState, norm: str) -> None:
        for idx, m in enumerate(st.open):
            if m.guid == norm:
                st.run_counted -= m.exact
                st.open.pop(idx)
                if st.hypotheses:
                    st.hypotheses = {(c - 1 if c > idx else c, b) for c, b in st.hypotheses}
                    st.trim()
                break

    def _is_match_solo_unlocked(self, m: _OpenMatch, playlist: int) -> bool:
        """Attribute solo vs party using queue timestamps when available so late party lines still apply."""
        matched: int | None = None
        found = False
        for q_at, solo_pid in self._queue_times:
            if abs(m.started_at - q_at) > _MAX_CLOCK_SKEW_S:
                continue
            if q_at <= m.started_at + QUEUE_TIME_SKEW_S:
                matched = solo_pid
                found = True
        if found:
            return matched == playlist
        return m.solo_queue

    def on_match_end(self, guid: str, playlist: int | None = None, owner_id: str | None = None, *,
                     won: bool | None = None, no_contest: bool = False, at: float | None = None) -> None:
        norm = live.normalize_guid(guid)
        if not norm:
            return
        ended_at = float(self._clock()) if at is None else float(at)
        with self._lock:
            self._note_account_unlocked(owner_id)
            started_at, solo_pid = self._match_start.pop(norm, (ended_at, self._last_queue_solo_pid))
            self._live_ended_guids.add(norm)
            if not owner_id or playlist not in RANKED_PLAYLISTS:
                return
            st = self._state_unlocked(playlist)
            self._remove_open_guid_unlocked(st, norm)
            if no_contest:
                return
            sign = 1 if won is True else -1 if won is False else 0
            # Reconcile an early Launch.log poll that raced ahead of this match's end event once.
            if st.early_credit is not None and not st.open:
                credit_df, credit_at, credit_solo, learn_step = st.early_credit
                time_ok = (
                    credit_at is None
                    or abs(ended_at - credit_at) > _MAX_CLOCK_SKEW_S
                    or ended_at <= credit_at + QUEUE_TIME_SKEW_S
                )
                if time_ok and (sign == 0 or sign * credit_df > 0):
                    st.early_credit = None
                    if (
                        learn_step
                        and credit_solo
                        and solo_pid == playlist
                        and sign != 0
                        and STEP_MIN <= abs(credit_df) <= STEP_MAX
                    ):
                        st.step = abs(credit_df)
                    st.run_counted += sign * st.step if sign != 0 else 0.0
                    return
                st.early_credit = None
            # A lost match reported late (via _abandon on the next match start) whose end already precedes
            # the newest solo line with a changed MMR is already settled by that line.
            if (
                sign == 0
                and st.anchor_at is not None
                and abs(ended_at - st.anchor_at) <= _MAX_CLOCK_SKEW_S
                and ended_at <= st.anchor_at
            ):
                return
            exact = sign * st.step if sign != 0 else 0.0
            st.run_counted += exact
            st.open.append(_OpenMatch(
                guid=norm,
                sign=sign,
                exact=exact,
                solo_queue=(solo_pid == playlist),
                started_at=started_at,
                ended_at=ended_at,
            ))

    def session_mmr(self, playlist: int | None) -> int | None:
        """Current session MMR delta for `playlist` since Rocket League opened, or None when refused."""
        with self._lock:
            return self._session_mmr_unlocked(playlist)

    def _session_mmr_unlocked(self, playlist: int | None) -> int | None:
        if playlist not in RANKED_PLAYLISTS or not self._account_trusted_unlocked():
            return None
        st = self._playlists.get(playlist)
        return 0 if st is None else st.total()

    def _segment_feasible_unlocked(self, segment: list[_OpenMatch], playlist: int, delta_f: float,
                                   step_raw: float) -> bool:
        """True when `delta_f` is a realistic Rocket League MMR change for `segment`."""
        w_s = l_s = w_p = l_p = unk = 0
        for m in segment:
            if m.sign == 0:
                unk += 1
            elif self._is_match_solo_unlocked(m, playlist):
                if m.sign > 0:
                    w_s += 1
                else:
                    l_s += 1
            else:
                if m.sign > 0:
                    w_p += 1
                else:
                    l_p += 1
        n_s = w_s + l_s
        net_s = w_s - l_s
        if n_s:
            if net_s == 0:
                d = min(4.0, 2.5 + 0.5 * n_s)
                s_lo, s_hi = -d, d
            else:
                if step_raw <= 12.0:
                    lo_1 = max(float(STEP_MIN), min(step_raw - 1.5, 7.5))
                    hi_1 = min(float(STEP_MAX) + 0.5, max(step_raw + 1.5, 11.5))
                else:
                    lo_1 = max(float(STEP_MIN), step_raw - 3.0)
                    hi_1 = min(float(STEP_MAX) + 0.5, step_raw + 3.0)
                extra = min(2.0, 0.5 * (n_s - abs(net_s)))
                if net_s > 0:
                    s_lo, s_hi = net_s * lo_1 - extra, net_s * hi_1 + extra
                else:
                    s_lo, s_hi = net_s * hi_1 - extra, net_s * lo_1 + extra
        else:
            s_lo = s_hi = 0.0

        n_p = w_p + l_p
        net_p = w_p - l_p
        if n_p:
            extra_p = min(4.0, 2.0 * min(w_p, l_p))
            if net_p > 0:
                p_lo, p_hi = net_p * 6.0 - extra_p, net_p * 12.5 + extra_p
            elif net_p < 0:
                p_lo, p_hi = net_p * 12.5 - extra_p, net_p * 6.0 + extra_p
            else:
                d_p = max(3.5, 2.0 * w_p)
                p_lo, p_hi = -d_p, d_p
        else:
            p_lo = p_hi = 0.0

        lo_k = s_lo + p_lo
        hi_k = s_hi + p_hi
        if unk == 0:
            return lo_k <= delta_f <= hi_k
        # Unknown matches are abandoned/lost ranked matches (not no-contest): each moves MMR by a win or loss.
        for wins_u in range(unk + 1):
            u_net = 2 * wins_u - unk
            if u_net > 0:
                u_lo, u_hi = u_net * 6.0, u_net * 12.5
            elif u_net < 0:
                u_lo, u_hi = u_net * 12.5, u_net * 6.0
            else:
                u_lo, u_hi = -3.5, 3.5
            if lo_k + u_lo <= delta_f <= hi_k + u_hi:
                return True
        return False

    @staticmethod
    def _eligible_count(st: _PlaylistState, queued_at: float | None) -> int:
        if queued_at is None or not st.open:
            return len(st.open)
        if abs(st.open[0].ended_at - queued_at) > _MAX_CLOCK_SKEW_S:
            return len(st.open)
        cutoff = queued_at + QUEUE_TIME_SKEW_S
        eligible = 0
        for m in st.open:
            if m.ended_at <= cutoff:
                eligible += 1
            else:
                break
        return eligible

    def _record_queue_time_unlocked(self, rec: _QueueRecord) -> None:
        if rec.queued_at is None:
            return
        solo_pid = rec.playlist if rec.solo else None
        self._queue_times.append((rec.queued_at, solo_pid))
        if len(self._queue_times) > _QUEUE_HISTORY_MAX:
            del self._queue_times[:-_QUEUE_HISTORY_MAX]

    def _prior_base_unlocked(self, playlist: int) -> float | None:
        if not self._prior_baselines:
            return None
        if self._account_seen is not None:
            key = (self._account_seen.lower(), playlist)
            if key in self._prior_baselines:
                return self._prior_baselines[key]
        if len(self.owner_ids) == 1:
            only = next(iter(self.owner_ids)).lower()
            for acct in (only, None):
                if (acct, playlist) in self._prior_baselines:
                    return self._prior_baselines[(acct, playlist)]
        return None

    def _apply_queue_unlocked(self, rec: _QueueRecord, *, catchup: bool = False,
                              poll_at: float | None = None) -> list[dict]:
        events: list[dict] = []
        self._record_queue_time_unlocked(rec)

        if not rec.solo or rec.playlist is None or rec.mmr is None or rec.raw_mmr is None:
            # Party, multi-playlist, non-ranked, or missing MMR: never use as baseline, step, or correction.
            self._last_queue_solo_pid = None
            return events

        pid = rec.playlist
        mmr = rec.mmr
        raw = rec.raw_mmr
        self._last_queue_solo_pid = pid
        st = self._state_unlocked(pid)
        before = self._session_mmr_unlocked(pid)
        eligible = self._eligible_count(st, rec.queued_at)

        if st.anchor_mmr is None or st.anchor_raw is None:
            # First solo queue for this playlist in this run. Keep every hypothesis for how many earlier
            # open matches (e.g. party matches or rejoined games) are already reflected in this first solo MMR.
            anchor_f = raw * 20 + 100
            hyps: set[tuple[int, int]] = set()
            if eligible > 0:
                prior_base = self._prior_base_unlocked(pid)
                if prior_base is not None:
                    delta_prior = anchor_f - prior_base
                    prior_int = round(prior_base)
                    prefix_sum = 0.0
                    for c in range(eligible + 1):
                        if c > 0:
                            prefix_sum += st.open[c - 1].exact
                        # Require within half a match of the counted sum so hidden off-PC matches are never folded in.
                        if abs(delta_prior - prefix_sum) > _PRIOR_HALF_MATCH_MMR:
                            continue
                        if c == 0:
                            if abs(delta_prior) <= 1.0:
                                hyps.add((0, prior_int))
                        elif self._segment_feasible_unlocked(st.open[:c], pid, delta_prior, st.step):
                            hyps.add((c, prior_int))
            if not hyps:
                prefix_sum = 0.0
                for c in range(eligible + 1):
                    if c > 0:
                        prefix_sum += st.open[c - 1].exact
                    hyps.add((c, round(anchor_f - prefix_sum)))
            st.anchor_mmr = mmr
            st.anchor_raw = raw
            st.anchor_at = rec.queued_at
            st.hypotheses = hyps
            st.catchup_unsettled = False
            st.early_credit = None
            st.trim()
        elif raw == st.anchor_raw:
            # Exact same raw MMR repeated by Rocket League: never erase counted open matches.
            if catchup and not st.open:
                st.catchup_unsettled = True
            return events
        else:
            prev_mmr = st.anchor_mmr
            delta_f = (raw - st.anchor_raw) * 20.0
            if catchup and not st.open:
                st.anchor_mmr = mmr
                st.anchor_raw = raw
                st.anchor_at = rec.queued_at
                st.catchup_unsettled = False
                st.early_credit = None
            elif eligible == 0:
                # No eligible open match yet: either an early poll ahead of MatchEnded, or an unseen pre-Backpost
                # match catching up. Keep early_credit once so an imminent MatchEnded does not double-count.
                st.anchor_mmr = mmr
                st.anchor_raw = raw
                st.anchor_at = rec.queued_at
                st.catchup_unsettled = False
                st.early_credit = (delta_f, rec.queued_at, True, True) if not st.open else None
            else:
                st.early_credit = None
                disp_old = st._display_hypothesis()
                next_hyps: set[tuple[int, int]] = set()
                disp_single_match: _OpenMatch | None = None
                for c_old, base in st.hypotheses:
                    for c_new in range(c_old + 1, eligible + 1):
                        seg = st.open[c_old:c_new]
                        if self._segment_feasible_unlocked(seg, pid, delta_f, st.step):
                            next_hyps.add((c_new, base))
                            if disp_old == (c_old, base) and c_new == c_old + 1:
                                disp_single_match = seg[0]

                if next_hyps:
                    st.hypotheses = next_hyps
                    disp_new = st._display_hypothesis()
                    if (
                        disp_old is not None
                        and disp_single_match is not None
                        and disp_new == (disp_old[0] + 1, disp_old[1])
                        and not st.catchup_unsettled
                        and self._is_match_solo_unlocked(disp_single_match, pid)
                        and disp_single_match.sign != 0
                        and disp_single_match.sign * delta_f > 0
                        and STEP_MIN <= abs(delta_f) <= STEP_MAX
                    ):
                        st.step = abs(delta_f)
                    st.catchup_unsettled = False
                elif st.catchup_unsettled and STEP_MIN <= abs(delta_f) <= STEP_MAX:
                    # Mid-run start left unseen pre-Backpost match(es) unsettled; preserve open matches when
                    # delta_f fits an unseen pre-Backpost result (keeping both 0 and 1 when eligible == 1).
                    disp = st._display_hypothesis()
                    base = disp[1] if disp is not None else prev_mmr
                    if eligible == 1:
                        st.hypotheses = {(0, base), (1, base)}
                    else:
                        st.hypotheses = {(0, base)}
                    st.catchup_unsettled = False
                else:
                    disp = st._display_hypothesis()
                    base = disp[1] if disp is not None else prev_mmr
                    seg_all = st.open[:eligible]
                    early_sign = 0
                    active_started = next(iter(self._match_start.values()))[0] if self._match_start else None
                    queue_after_active = (
                        active_started is not None
                        and (
                            rec.queued_at is None
                            or abs(active_started - rec.queued_at) > _MAX_CLOCK_SKEW_S
                            or rec.queued_at >= active_started
                        )
                    )
                    if queue_after_active and not st.catchup_unsettled:
                        # An active match has not ended yet: check if a queue written after it started includes it.
                        for cand_sign in (1, -1):
                            hyp_live = _OpenMatch("", cand_sign, cand_sign * st.step, True)
                            if self._segment_feasible_unlocked([*seg_all, hyp_live], pid, delta_f, st.step):
                                early_sign = cand_sign
                                break
                    if early_sign != 0:
                        st.hypotheses = {(eligible, base)}
                        st.early_credit = (early_sign * st.step, rec.queued_at, False, False)
                    elif (
                        eligible >= 2
                        and not st.catchup_unsettled
                        and seg_all[0].sign != 0
                        and seg_all[0].sign * delta_f > 0
                        and STEP_MIN <= abs(delta_f) <= STEP_MAX
                        and sum(m.sign for m in seg_all) * delta_f <= 0
                    ):
                        # Delayed unsettled-step reading for an earlier match (e.g. +15 for W1 after L2):
                        # settle only that match and preserve the later match instead of erasing it.
                        if self._is_match_solo_unlocked(seg_all[0], pid):
                            st.step = abs(delta_f)
                        st.hypotheses = {(1, base)}
                    else:
                        if (
                            eligible == 1
                            and not st.catchup_unsettled
                            and self._is_match_solo_unlocked(seg_all[0], pid)
                            and seg_all[0].sign != 0
                            and seg_all[0].sign * delta_f > 0
                            and STEP_MIN <= abs(delta_f) <= STEP_MAX
                        ):
                            st.step = abs(delta_f)
                        st.hypotheses = {(eligible, base)}
                    st.catchup_unsettled = False

                st.anchor_mmr = mmr
                st.anchor_raw = raw
                st.anchor_at = rec.queued_at
                st.trim()

        after = self._session_mmr_unlocked(pid)
        if after is not None and after != before:
            events.append({"event": "session", "playlist": pid, "total": after})
        return events

    def _apply_replayed_match_unlocked(self, m: _SeedMatch, solo_pid: int | None) -> None:
        self._note_account_unlocked(m.owner_id)
        if m.playlist not in RANKED_PLAYLISTS:
            return
        st = self._state_unlocked(m.playlist)
        self._remove_open_guid_unlocked(st, m.guid)
        exact = m.sign * st.step if m.sign != 0 else 0.0
        st.run_counted += exact
        st.open.append(_OpenMatch(
            guid=m.guid,
            sign=m.sign,
            exact=exact,
            solo_queue=(solo_pid == m.playlist),
            started_at=m.started_at,
            ended_at=m.ended_at,
        ))

    def _replay_timeline_unlocked(
        self,
        records: list[_QueueRecord],
        seed: _DbSeed,
        poll_at: float,
    ) -> list[dict]:
        """Replay seeded DB matches, any pre-poll live matches, and catch-up Launch.log queues in time order."""
        before = {pid: self._session_mmr_unlocked(pid) for pid in RANKED_PLAYLISTS}
        if seed.prior_baselines:
            self._prior_baselines = dict(seed.prior_baselines)

        # Preserve any truly live matches that finished before the first poll completed.
        pre_live: list[_SeedMatch] = []
        for pid, st in self._playlists.items():
            for m in st.open:
                if m.guid not in self._fault_seeded_guids:
                    pre_live.append(_SeedMatch(
                        guid=m.guid,
                        playlist=pid,
                        sign=m.sign,
                        started_at=m.started_at,
                        ended_at=m.ended_at,
                        owner_id=self._account_seen,
                    ))
        skip_guids = {m.guid for m in pre_live} | set(self._match_start) | self._live_ended_guids
        all_matches = [m for m in seed.matches if m.guid not in skip_guids] + pre_live

        if all_matches or self._pending_records:
            # Rebuild per-playlist state cleanly from chronological match + queue events.
            self._playlists = {}
            self._last_queue_solo_pid = None
            self._queue_times = []
            self._fault_seeded_guids = set()

        if all_matches:
            # Priority on equal timestamps: 0=match_end, 1=queue, 2=match_start.
            timeline: list[tuple[float, int, int, object]] = []
            seq = 0
            last_q_ts = float("-inf")
            for rec in records:
                q_ts = rec.queued_at if rec.queued_at is not None else last_q_ts
                if rec.queued_at is not None:
                    last_q_ts = rec.queued_at
                timeline.append((q_ts, 1, seq, rec))
                seq += 1
            for m in all_matches:
                if m.started_at < m.ended_at:
                    timeline.append((m.started_at, 2, seq, ("start", m)))
                    seq += 1
                timeline.append((m.ended_at, 0, seq, ("end", m)))
                seq += 1
            timeline.sort(key=lambda item: (item[0], item[1], item[2]))

            started_solo: dict[str, int | None] = {}
            seeded_playlists: set[int] = set()
            for _, kind, _, payload in timeline:
                if kind == 1:
                    rec = payload  # type: ignore[assignment]
                    q_catchup = rec.playlist not in seeded_playlists if rec.playlist is not None else True
                    self._apply_queue_unlocked(rec, catchup=q_catchup, poll_at=poll_at)
                elif kind == 2:
                    _, m = payload  # type: ignore[misc]
                    started_solo[m.guid] = self._last_queue_solo_pid
                else:
                    _, m = payload  # type: ignore[misc]
                    solo_pid = started_solo.pop(m.guid, self._last_queue_solo_pid)
                    self._apply_replayed_match_unlocked(m, solo_pid)
                    if m.playlist in RANKED_PLAYLISTS:
                        seeded_playlists.add(m.playlist)
        else:
            for rec in records:
                self._apply_queue_unlocked(rec, catchup=True, poll_at=poll_at)

        events: list[dict] = []
        for pid in sorted(self._playlists):
            if pid not in RANKED_PLAYLISTS:
                continue
            after = self._session_mmr_unlocked(pid)
            if after is not None and after != before[pid]:
                events.append({"event": "session", "playlist": pid, "total": after})
        return events

    def _seed_on_read_fault(self) -> list[dict]:
        """When Launch.log is unreadable on the first poll after a restart, still seed DB matches once."""
        if self._db_path is None:
            return []
        with self._lock:
            if self._seen_any_poll or self._db_seeded_initial:
                return []
        poll_at = float(self._clock())
        seed = _read_db_seed(self._db_path, self.owner_ids, None, False, poll_at)
        if seed is None:
            return []
        with self._lock:
            if self._seen_any_poll:
                return []
            self._db_seeded_initial = True
            if not seed.matches and not seed.prior_baselines:
                return []
            before = {pid: self._session_mmr_unlocked(pid) for pid in RANKED_PLAYLISTS}
            if seed.prior_baselines:
                self._prior_baselines = dict(seed.prior_baselines)
            skip_guids = set(self._match_start) | self._live_ended_guids
            for m in seed.matches:
                if m.guid in skip_guids:
                    continue
                self._apply_replayed_match_unlocked(m, None)
                self._fault_seeded_guids.add(m.guid)
            events: list[dict] = []
            for pid in sorted(self._playlists):
                if pid not in RANKED_PLAYLISTS:
                    continue
                after = self._session_mmr_unlocked(pid)
                if after is not None and after != before[pid]:
                    events.append({"event": "session", "playlist": pid, "total": after})
            return events

    def poll(self) -> list[dict]:
        """Read any new complete queue lines off the lock, then apply them under the lock."""
        try:
            rotated, records = self._tail.read_new()
        except Exception as exc:
            logutil.warn("live_mmr", exc, "Launch.log read failed", once="live-mmr-read")
            return self._seed_on_read_fault()
        poll_at = float(self._clock())
        log_open, log_open_is_utc = self._tail.open_epoch(records)
        seed: _DbSeed | None = None
        if self._db_path is not None:
            with self._lock:
                need_seed = (
                    rotated
                    or not self._db_seeded_initial
                    or (log_open is not None and not self._db_seeded_with_log)
                )
            if need_seed:
                seed = _read_db_seed(self._db_path, self.owner_ids, log_open, log_open_is_utc, poll_at)
        with self._lock:
            if rotated:
                self._reset_session_unlocked()
            log_present = self._tail._file_id is not None
            is_catchup = not self._seen_any_poll
            if log_present:
                self._seen_any_poll = True
            if seed is not None:
                self._db_seeded_initial = True
                if log_open is not None or seed.run_start is not None:
                    self._db_seeded_with_log = True
                if is_catchup or (not self._db_matches_seeded and seed.run_start is not None):
                    replay_records = [*self._pending_records, *records]
                    if seed.run_start is not None:
                        self._db_matches_seeded = True
                        self._pending_records.clear()
                    elif self._db_path is not None:
                        self._pending_records = replay_records[-_QUEUE_HISTORY_MAX:]
                    return self._replay_timeline_unlocked(replay_records, seed, poll_at)
                self._pending_records.clear()
                if seed.prior_baselines and not self._prior_baselines:
                    self._prior_baselines = dict(seed.prior_baselines)
            elif self._db_path is not None and not self._db_matches_seeded and records:
                # Retain parsed queue records until a failed DB seed read succeeds on a later poll.
                self._pending_records.extend(records)
                if len(self._pending_records) > _QUEUE_HISTORY_MAX:
                    del self._pending_records[:-_QUEUE_HISTORY_MAX]
            events: list[dict] = []
            for rec in records:
                events.extend(self._apply_queue_unlocked(rec, catchup=is_catchup, poll_at=poll_at))
            return events


class LiveMmrWatch:
    """Daemon thread that tails Launch.log while Rocket League runs and posts ("mmr", event) to `emit`."""

    def __init__(self, owner_ids=(), emit=None, rl_running=None, *, log_path: Path | str | None = None,
                 db_path: Path | str | None = None, poll_s: float = _DEFAULT_POLL_S,
                 idle_s: float = _DEFAULT_IDLE_S, clock=time.time):
        self.tracker = LiveMmrTracker(owner_ids=owner_ids, log_path=log_path, db_path=db_path, clock=clock)
        self.emit = emit or (lambda msg: None)
        self._rl_running = rl_running
        self._log_path_override = log_path
        self._poll_s = max(0.01, float(poll_s))
        self._idle_s = max(0.05, float(idle_s))
        self._stop = threading.Event()
        self._wake = threading.Event()
        self.thread: threading.Thread | None = None
        self._was_running = False

    def start(self) -> threading.Thread | None:
        from backpost import playback
        if self._log_path_override is None and (
            os.environ.get(launchlog.DISABLE_ENV) == "1" or playback.active()
        ):
            return None
        self.thread = threading.Thread(target=self._run, name="backpost-live-mmr", daemon=True)
        self.thread.start()
        return self.thread

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def session_mmr(self, playlist: int | None) -> int | None:
        return self.tracker.session_mmr(playlist)

    def has_baseline(self, playlist: int) -> bool:
        return self.tracker.has_baseline(playlist)

    def on_match_start(self, guid: str, owner_id: str | None = None, *, at: float | None = None) -> None:
        self.tracker.on_match_start(guid, owner_id=owner_id, at=at)
        self._wake.set()

    def on_match_end(self, guid: str, playlist: int | None = None, owner_id: str | None = None, *,
                     won: bool | None = None, no_contest: bool = False, at: float | None = None) -> None:
        self.tracker.on_match_end(
            guid, playlist=playlist, owner_id=owner_id, won=won, no_contest=no_contest, at=at,
        )
        self._wake.set()

    def _is_rl_up(self) -> bool:
        if self._rl_running is not None:
            try:
                return bool(self._rl_running())
            except Exception as exc:
                logutil.warn("live_mmr", exc, "Rocket League running check", once="live-mmr-rl")
                return False
        from backpost import opener
        try:
            return bool(opener.rl_running())
        except Exception as exc:
            logutil.warn("live_mmr", exc, "Rocket League running check", once="live-mmr-rl")
            return False

    def _run(self) -> None:
        while not self._stop.is_set():
            up = self._is_rl_up()
            if up:
                self._was_running = True
                for ev in self.tracker.poll():
                    try:
                        self.emit(("mmr", ev))
                    except Exception as exc:
                        logutil.warn("live_mmr", exc, "emit failed", once="live-mmr-emit")
                wait_s = self._poll_s
            else:
                if self._was_running:
                    self._was_running = False
                    self.tracker.rl_closed()
                wait_s = self._idle_s
            self._wake.wait(wait_s)
            self._wake.clear()
