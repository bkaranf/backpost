"""Live analysis (silent watcher): a daemon
thread that reads the Rocket League Stats API WebSocket and stores each match's events in live_events.
Nothing is said or shown during live play."""
from __future__ import annotations

import json
import queue
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from backpost.livestream import StreamState
from backpost import timeutil
from backpost import live_stats, logutil
from backpost.logutil import warn

UPDATE_STORE_GAP_S = 5.0  # at most one stored UpdateState per 5 s
OPENING_EVENTS = ("MatchCreated", "MatchInitialized")
# The events that only a client in the match gets. Seen again after the owner left, they prove a rejoin
REJOIN_EVENTS = (*OPENING_EVENTS, "CountdownBegin", "RoundStarted")
TEARDOWN_LEAVE_S = 1.0  # An owner PlayerLeft this close before MatchDestroyed is RL's teardown
RETRY_S = 5.0
END_EVENTS = ("MatchEnded", "PodiumStart", "MatchDestroyed")
NO_CONTEST = -1  # WinnerTeamNum of a match that the game cancelled (since Rocket League v2.76)
# The meta key that LiveClient.correct_no_contest writes with its rows. It is in the database and not in a file beside
# it: a restored older backup has no mark, so its saved results are corrected at the next start.
NO_CONTEST_CORRECTED_KEY = "no_contest_corrected"
SHORT_EVENT = "BackpostShort"  # The live finding 'owner's team a player down' for the replay pass
# The team facts stored in the SHORT_EVENT row and the live json result
TEAM_FACTS = ("short", "full_seconds", "short_goal_clocks", "all_present")
OT_CLOCK_BASE = 300  # An overtime goal clock is stored as 300 + seconds
REGULATION_S = 300  # A first clock reading below this means the stream joined after kickoff (full_seconds None)
SOURCES = ("stats_api", "capture", "backpost")  # "capture": stored rows from the removed boost OCR
# live writes: rows wait in a bounded queue (matches rows are never evicted). At the end of an ordinary websocket
# tick the queue is written in one transaction with a single try (at most LIVE_BUSY_TIMEOUT_MS of lock wait), at
# most once per WRITE_GAP_S (each commit syncs the WAL to disk). Written at once: a matches row (at the end of its
# tick, unless the last try failed); the queue before the match-end hooks run, at a disconnect and at shutdown (with
# the buffered stats rows) retries up to WRITE_RETRIES times, WRITE_BACKOFF_S apart. A direct _store outside a tick
# and the start's repair_ledger and correct_no_contest use the same bounded retry.
WRITE_RETRIES = 3
WRITE_BACKOFF_S = 0.5
WRITE_QUEUE_MAX = 500
WRITE_GAP_S = 2.0
SHUTDOWN_WRITE_WAIT_S = 3.0  # shutdown waits at most this long for the live thread to write the queue
LIVE_BUSY_TIMEOUT_MS = 100  # sqlite lock wait per try (connect included) on the live connection
# outcome ledger: the mode from the playlist id first, else the owner match's player count
MODE_BY_PLAYERS = {2: "1v1", 4: "2v2", 6: "3v3"}


def _mode_for(playlist_id, player_count) -> str:
    from backpost import report_fmt
    fixed = report_fmt.PLAYLIST_MODES.get(playlist_id) if playlist_id is not None else None
    return fixed or MODE_BY_PLAYERS.get(player_count, "other")
PARK_KMH = 3
MOVE_KMH = 8
FREEPLAY_DWELL_S = 5.0
FREEPLAY_SILENCE_S = 3.0
FREEPLAY_PLAYLIST = 9  # Free Play's Game.PlaylistId
KMH_PER_UU = 0.036        # Stats API Speed is km/h; uu/s = km/h / 0.036
LIVE_METRIC_MIN_SAMPLES = 30  # Fewer live-play samples give None metrics
# A match that ends with no end event is stored as lost (matches.outcome 'abandoned', matches.end_reason one of
# game_exited, link_lost, superseded, owner_left, engine_restart; matches.LOST_WORDS names each): Rocket League closed
# while it was open; the Stats API link dropped and the match did not come back; a new MatchGuid arrived while it was
# open; the owner's PlayerLeft and then a new match; found open at the engine's start
ORPHAN_LOOKBACK_S = 6 * 3600  # The engine start looks this far back for the newest match with events
# live_events.received_at as epoch seconds in SQL. A number stays; the one legacy text form on owner rows
# (naive local 'YYYY-MM-DDTHH:MM:SS', as db.prune_live_events reads it) is converted; any other value is NULL (left out).
_RECEIVED_EPOCH = ("(CASE WHEN typeof(received_at) IN ('real', 'integer') THEN received_at "
                   "WHEN typeof(received_at) = 'text' AND length(received_at) = 19 AND received_at GLOB "
                   "'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]' "
                   "THEN (julianday(received_at, 'utc') - 2440587.5) * 86400.0 END)")


_COACH_SHA: list[str] = []  # The first sha read in this process (the loaded code does not change)


def coach_version() -> str:
    """The short git sha of the running checkout (`git rev-parse --short HEAD`), or "unknown"; when frozen,
    '0.1.N+sha' from the shipped build_info.json, then git, then the installed sq.version (git runs
    through Popen). A read sha is kept for the process, so a git
    call that times out under CPU load cannot stamp "unknown" on one client's rows while another got the sha."""
    if _COACH_SHA:
        return _COACH_SHA[0]
    import sys
    frozen = getattr(sys, "frozen", False)
    # An installed build has no git checkout; build_release ships backpost/build_info.json
    sha = _frozen_build_info(sys) if frozen else "unknown"
    if sha == "unknown":
        sha = _read_coach_version()
    if sha == "unknown" and frozen:
        sha = _installed_sq_version(sys)
    if sha != "unknown":
        _COACH_SHA.append(sha)
    return sha


def runtime_info() -> dict[str, str]:
    """Loaded Python and SQLite versions of this running process. Queries SELECT sqlite_version() on an in-memory
    connection so the loaded sqlite3.dll itself answers."""
    import platform
    import sqlite3
    import struct
    con = sqlite3.connect(":memory:")
    try:
        queried = str(con.execute("SELECT sqlite_version()").fetchone()[0])
    finally:
        con.close()
    bits = struct.calcsize("P") * 8
    return {
        "python": platform.python_version(),
        "arch": platform.machine() or f"{bits}-bit",
        "bits": str(bits),
        "sqlite": queried,
        "sqlite_module": sqlite3.sqlite_version,
    }


def runtime_version() -> str:
    """One-line runtime banner for logs and diagnostics: 'Python 3.15.3 (AMD64), SQLite 3.53.4'."""
    info = runtime_info()
    return f"Python {info['python']} ({info['arch']}), SQLite {info['sqlite']}"


def _frozen_build_info(sys) -> str:
    """'<version>+<sha>' from <_MEIPASS>/backpost/build_info.json (written by tools/build_release.py), or "unknown"."""
    try:
        info = json.loads((Path(getattr(sys, "_MEIPASS", "")) / "backpost" / "build_info.json")
                          .read_text(encoding="utf-8"))
        ver, sha = str(info.get("version") or "").strip(), str(info.get("sha") or "").strip()
    except (OSError, ValueError, AttributeError):  # silent: no build_info.json: next step of the version fallback
        return "unknown"
    return f"{ver}+{sha}" if ver and sha else (ver or sha or "unknown")


def _installed_sq_version(sys) -> str:
    """The <version> of the Velopack nuspec <exe dir>/sq.version (no sha), or "unknown"."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.parse(Path(sys.executable).resolve().parent / "sq.version").getroot()
    except (OSError, ET.ParseError):  # silent: no sq.version: the version reads unknown
        return "unknown"
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] == "version" and el.text and el.text.strip():
            return el.text.strip()
    return "unknown"


def _read_coach_version() -> str:
    try:
        with subprocess.Popen(["git", "rev-parse", "--short", "HEAD"], cwd=str(Path(__file__).resolve().parent),
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                              text=True, encoding="utf-8", errors="replace",
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
            try:
                out, _ = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired as exc:
                warn("live", exc, "git version read")
                proc.kill()
                return "unknown"
    except (OSError, subprocess.SubprocessError) as exc:
        warn("live", exc, "git version read")
        return "unknown"
    sha = (out or "").strip()
    return sha if proc.returncode == 0 and sha else "unknown"


def _ledger_now() -> datetime:
    """The ledger row's ended_at clock (seam: a headless replay pins it to the recording's wall time)
    timeutil.now_iso(), the one clock."""
    return datetime.fromisoformat(timeutil.now_iso())


def _started_iso(start_wall: float | None, end_dt: datetime) -> str | None:
    """UTC ISO text to the second for a match's start wall epoch when known and strictly before end_dt
    (at the stored second resolution), else None."""
    if start_wall is None:
        return None
    try:
        started = datetime.fromtimestamp(float(start_wall), timezone.utc).replace(microsecond=0)
    except (TypeError, ValueError, OverflowError, OSError) as exc:
        warn("live", exc, "match start time")
        return None
    ended = end_dt.astimezone(timezone.utc).replace(microsecond=0)
    return started.isoformat(timespec="seconds") if started < ended else None


def is_no_contest(data) -> bool:
    """Whether the data of a MatchEnded event name no contest: a cancelled match, no win and no loss for either team.
    The one check of it, for the live event and for its stored copy (live_events)."""
    winner = data.get("WinnerTeamNum") if isinstance(data, dict) else None
    return isinstance(winner, int) and not isinstance(winner, bool) and winner == NO_CONTEST


def ledger_outcome(st: "LiveState") -> tuple[int, int, int | None, str]:
    """(own, opp, won, outcome) of an ended match whose owner team is known: scores as the match card shows them;
    abandoned when the game names no contest, whatever the score; else the outcome from the match's winner
    (MatchEnded WinnerTeamNum, else Game.Winner), else from an unequal score; abandoned by the abandon rule or when
    neither decides it. An ended-early match is decided by its score."""
    team = st.owner_team
    own = st.scores.get(team, 0)
    opp = max((s for t, s in st.scores.items() if t != team), default=0)
    if st.no_contest or (st.abandoned and not st.ended_early):
        return own, opp, None, "abandoned"
    if st.winner_team is not None:
        return (own, opp, 1, "win") if st.winner_team == team else (own, opp, 0, "loss")
    if own != opp:
        return (own, opp, 1, "win") if own > opp else (own, opp, 0, "loss")
    return own, opp, None, "abandoned"


def _runs_of(con, state: str, ended: list) -> list[tuple]:
    """(id, started_at, ended_at) of the closed runs (rl_sessions) in this state whose window holds one of these
    ledger ends (stored ended_at)."""
    from backpost import focus
    times = [when for when in (focus.stored_local(text) for text in ended) if when is not None]
    out = []
    for sid, started_at, ended_at in con.execute(
            "SELECT id, started_at, ended_at FROM rl_sessions WHERE state = ? ORDER BY id", (state,)).fetchall():
        start, end = focus.stored_local(started_at), focus.stored_local(ended_at)
        if start is not None and end is not None and any(start <= when <= end + focus.RUN_END_PAD for when in times):
            out.append((sid, started_at, ended_at))
    return out


def _reopen_empty_runs(con, ended: list) -> list[int]:
    """The closed runs (rl_sessions) judged 'empty' whose window holds one of these ledger ends (stored ended_at)
    and that now hold a game or a live-only match (focus.run_games / run_live_only, the close's own test) go back
    to 'analysing': watcher.advance_sessions judges them again, as any closed run. A match played before the account
    was picked gets its row only from the repair, after its run was judged. Each counts as opened (app_opened_at,
    as the rows from before that column, db.py): a run found again at a start never opens the app's Session page.
    The caller commits. Returns their ids."""
    from backpost import focus
    out = []
    for sid, started_at, ended_at in _runs_of(con, "empty", ended):
        if focus.run_games(con, started_at, ended_at) or focus.run_live_only(con, started_at, ended_at):
            con.execute("UPDATE rl_sessions SET state = 'analysing', app_opened_at = COALESCE(app_opened_at, ?) "
                        "WHERE id = ? AND state = 'empty'", (timeutil.now_iso(), sid))
            out.append(sid)
    return out


def _close_runs_left_empty(con, ended: list) -> list[int]:
    """The 'ready' runs whose window holds one of these ledger ends and that now hold no game and no live-only match
    are 'empty', as watcher.advance_sessions judges such a run at its close: the app lists no run without a match.
    The caller commits. Returns their ids."""
    from backpost import focus
    out = [sid for sid, started_at, ended_at in _runs_of(con, "ready", ended)
           if not focus.run_games(con, started_at, ended_at) and not focus.run_live_only(con, started_at, ended_at)]
    con.executemany("UPDATE rl_sessions SET state = 'empty' WHERE id = ? AND state = 'ready'", [(sid,) for sid in out])
    return out


def primary_to_player_id(primary_id) -> str:
    """Stats API PrimaryId "Epic|<id>|0" -> config player id "Epic:<id>" (first two `|` fields). The third
    field is the splitscreen index; only '0' (or none) is the account itself, a guest "Epic|<id>|1" maps to the
    distinct key "Epic:<id>#1" so it never matches the owner."""
    parts = str(primary_id or "").split("|")
    if len(parts) < 2:
        return parts[0]
    key = ":".join(parts[:2])
    index = parts[2].strip() if len(parts) >= 3 else ""
    return key if index in ("", "0") else f"{key}#{index}"


def normalize_guid(guid) -> str:
    """MatchGuid / replay MatchGUID in comparable form: upper case, hyphens removed."""
    return str(guid or "").replace("-", "").upper()


def decode(raw) -> dict:
    """One Stats API message -> {"Event": str, "Data": dict}; Data may arrive as an object or a JSON string."""
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    msg = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(msg, dict):
        raise ValueError("message is not an object")
    data = msg.get("Data")
    if isinstance(data, str):
        data = json.loads(data) if data.strip() else {}
    if not isinstance(data, dict):
        data = {}
    return {"Event": str(msg.get("Event", "")), "Data": data}


def real_goal(data: dict) -> bool:
    """GoalScored fires twice per goal; the second (at replay end) has an empty Scorer name: not a goal."""
    # The copy is GoalSpeed 0, GoalTime 0, Scorer {"Name": "", ...}; stored verbatim.
    scorer = data.get("Scorer")
    return isinstance(scorer, dict) and bool(str(scorer.get("Name") or "").strip())


def _int(value) -> int:
    """A scoreboard number as an int (0 for a missing or non-number value)."""
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def scoreboard_clock(secs, overtime) -> str | None:
    """The game clock as the scoreboard shows it ("4:37", "+0:42" in overtime); None without a reading."""
    if not isinstance(secs, (int, float)) or isinstance(secs, bool):
        return None
    return clock_label(secs, overtime).removesuffix(" left")


def clock_label(secs, overtime) -> str:
    """"m:ss left" in regulation, "+m:ss" in overtime (Game.TimeSeconds counts up in overtime)."""
    s = max(0, int(round(float(secs)))) if isinstance(secs, (int, float)) and not isinstance(secs, bool) else 0
    return f"+{s // 60}:{s % 60:02d}" if overtime else f"{s // 60}:{s % 60:02d} left"


def _same_player(p, name, team) -> bool:
    return isinstance(p, dict) and name is not None and p.get("Name") == name and p.get("TeamNum") == team


@dataclass(frozen=True)
class FreePlaySnapshot:
    active: bool = False
    session_id: int | None = None
    speed_kmh: float | None = None
    parked_s: float = 0.0
    parked: bool = False  # This sample is at rest (parked_s is still 0 on the first still sample)
    moving_s: float = 0.0
    driving: bool = False  # Set on the first sample over MOVE_KMH or boosting; cleared parked/no car
    touches: int | None = None
    touches_base: int | None = None
    goals: int = 0
    paused: bool = False
    offline_gameplay: bool = False  # LiveClient's empty-guid gameplay flag (never set by the tracker)


class FreePlayTracker:
    """Empty-guid, playlist-9 owner sessions; publish one immutable value per feed.

    Park/drive time comes only from observed speed samples. Idle ticks expire a
    silent stream, while pause and unknown speed freeze the motion counters.
    """

    def __init__(self, owner_ids=()):
        self.owner_ids = {str(x) for x in owner_ids}
        self._serial = 0
        self.reset()

    def reset(self) -> None:
        self._snapshot = FreePlaySnapshot()
        self._last_state: float | None = None
        self._motion_t: float | None = None
        self._motion: str | None = None
        self._dwell_s = 0.0
        self._owner_name: str | None = None

    def snapshot(self) -> FreePlaySnapshot:
        """Safe for another thread to retain: the published value is never mutated."""
        return self._snapshot

    def feed(self, event_name, data: dict, t: float) -> None:
        if data.get("MatchGuid") or event_name in ("MatchCreated", "MatchDestroyed", "PlayerLeft"):
            self.reset()
            return
        snap = self._snapshot
        if event_name == "MatchUnpaused" and snap.paused:
            self._snapshot = replace(snap, paused=False)
            self._last_state = t  # allow the next state to arrive after pause silence
            self._motion_t = None
            return
        if (self._last_state is not None and not snap.paused
                and t - self._last_state >= FREEPLAY_SILENCE_S):
            self.reset()
            snap = self._snapshot
        if event_name == "MatchPaused" and snap.session_id is not None:
            self._snapshot = replace(snap, paused=True)
            self._motion_t = None
            return
        if event_name == "GoalScored" and snap.session_id is not None and not snap.paused and real_goal(data):
            scorer = data["Scorer"]
            mine = (primary_to_player_id(scorer.get("PrimaryId")) in self.owner_ids
                    if scorer.get("PrimaryId") else scorer.get("Name") == self._owner_name)
            if mine:
                self._snapshot = replace(snap, goals=snap.goals + 1)
            return
        if event_name != "UpdateState":
            return
        game = data.get("Game") or {}
        players = data.get("Players") or []
        if (game.get("PlaylistId") != 9 or len(players) != 1 or not isinstance(players[0], dict)
                or primary_to_player_id(players[0].get("PrimaryId")) not in self.owner_ids):
            self.reset()
            return
        p = players[0]
        if snap.session_id is None:
            self._serial += 1
            snap = FreePlaySnapshot(session_id=self._serial)
        elif not snap.paused and self._last_state is not None:
            self._dwell_s += max(0.0, t - self._last_state)
        self._last_state = t
        self._owner_name = p.get("Name")
        if snap.paused:
            return  # even builds sending frozen UpdateStates must not advance counters
        touches = p.get("Touches")
        base = snap.touches_base
        if not isinstance(touches, int) or isinstance(touches, bool):
            touches = None
        elif base is None or touches < base or (snap.touches is not None and touches < snap.touches):
            base = touches
        snap = replace(snap, active=self._dwell_s >= FREEPLAY_DWELL_S, touches=touches, touches_base=base)
        speed = p.get("Speed")
        if not isinstance(speed, (int, float)) or isinstance(speed, bool):
            self._motion_t = None  # no speed evidence for this interval; keep the published counters
            self._snapshot = snap
            return
        dt = 0.0 if self._motion_t is None else max(0.0, t - self._motion_t)
        parked, moving, driving = snap.parked_s, snap.moving_s, snap.driving
        boosting = p.get("bBoosting", False) is True
        if p.get("bHasCar") is not True:
            motion, parked, moving, driving = None, 0.0, 0.0, False
        elif speed > MOVE_KMH:
            motion, parked, driving = "moving", 0.0, True
            moving = moving + dt if self._motion == motion else 0.0
        elif speed <= PARK_KMH and not boosting:
            motion, moving, driving = "parked", 0.0, False
            parked = parked + dt if self._motion == motion else 0.0
        else:
            motion, moving = None, 0.0  # hysteresis: preserve park progress (and driving) in the gap
            driving = driving or boosting
        self._motion, self._motion_t = motion, t
        self._snapshot = replace(snap, speed_kmh=float(speed), parked_s=parked, moving_s=moving, driving=driving,
                                 parked=motion == "parked")


class LiveState:
    """Per-match state fed by every event (phase, clock, players, scores, owner)."""

    def __init__(self, owner_ids=()):
        self.owner_ids = {str(x) for x in owner_ids}
        self._reset(None)

    def _reset(self, guid) -> None:
        self.match_guid = guid
        self.phase = "live"        # live | countdown | replay | ended (live until told otherwise)
        self.paused = False
        self.game_replay = False   # Game.bReplay
        self.last_t: float | None = None
        self.started_wall: float | None = None  # Wall epoch of the first fed event of this MatchGuid
        self.owner_name: str | None = None
        self.owner_team: int | None = None
        self.touches: int | None = None
        self.clock: float | None = None
        self.goal_after_clock = False  # a real goal can arrive while the integer clock still reads 1
        self.overtime = False
        self.scores: dict[int, int] = {}
        self.players: list[dict] = []   # last UpdateState Players before MatchEnded (overlay match card)
        self.player_count = 0           # Most players seen in one UpdateState (a leaver keeps the mode)
        self.playlist_id: int | None = None  # Game.PlaylistId when the Stats API sends it
        self.winner_team: int | None = None  # MatchEnded WinnerTeamNum, else the team named by Game.Winner
        # MatchEnded named no contest. Not `abandoned`: that flag lets a match open again, and this one is over
        self.no_contest = False
        self.ended_seen = False         # MatchEnded seen: later UpdateStates (owner alone, zero stats) are ignored
        self.abandoned = False          # ended without MatchEnded, a sticky winner or a decided score
        # Abandoned, but the owner played on and a teammate's leave / forfeit ended it on an unequal score
        # after live play: the live report and match card take the result from the score ("Ended early")
        self.ended_early = False
        self.owner_left = False         # The owner's PlayerLeft was seen for this match
        self.owner_left_t: float | None = None  # now_s of that PlayerLeft
        self.has_winner = False  # sticky: any UpdateState of this match had Game.bHasWinner true (reset per match)
        self.card_due = False           # the match just ended (MatchEnded or abandoned): the client posts the card
        self.kicked_off = False         # RoundStarted seen or the game clock moved: the match had play
        self.in_menu = False            # MatchDestroyed seen: back in the menus
        self.destroyed_t: float | None = None  # now_s of that MatchDestroyed
        self.rejoined = False           # The owner came back to this match: its next end replaces the first result
        # The owner's live-play speed samples (km/h) and this match's real goals, for the `ended` info
        self.speed_kmh_sum = 0.0
        self.speed_samples = 0
        self.supersonic_samples = 0
        self.goals_live: list[dict] = []
        # Player id -> TeamNum seen in this match; non-owner leaves not followed by a rejoin (now_s)
        self.teams: dict[str, int] = {}
        self.left: dict[str, float] = {}
        self.short = False  # the owner's team ended a player down (set at the first end event)
        # The current roster (player id -> TeamNum of the last UpdateState); the play
        # seconds by the game clock per (roster, leaves) state; each real goal's (clock, team, roster, leaves); and
        # the facts derived from them at the first end event (_team_facts)
        self._roster: dict[str, int] = {}
        self._segments: list[list] = []
        self._goal_states: list[tuple] = []
        self._from_start = False  # The first clock reading of this match was the regulation start
        self.full_seconds: int | None = None
        self.short_goal_clocks: list[int] = []
        self.all_present = True

    def live(self) -> bool:
        return self.phase == "live" and not self.paused and not self.game_replay

    def _advance(self, now_s: float) -> None:
        self.last_t = now_s if self.last_t is None else max(self.last_t, now_s)

    def _set_clock(self, secs, overtime) -> None:
        if isinstance(secs, (int, float)) and not isinstance(secs, bool):
            if not self.ended_seen:
                self._play(float(secs), bool(overtime))
            self.clock, self.overtime = float(secs), bool(overtime)
            self.goal_after_clock = False

    def _decided(self) -> bool:
        """An unequal regulation score at zero; at 1 s a later goal accounts for the clock's lag. In
        overtime the scores are level until the golden goal, so an unequal overtime score is decided (the owner
        may queue on before MatchEnded arrives)."""
        unequal = 0 in self.scores and 1 in self.scores and self.scores[0] != self.scores[1]
        if self.overtime:
            return bool(unequal)
        expired = self.clock is not None and (self.clock <= 0 or
                                              (self.clock <= 1 and self.goal_after_clock))
        return bool(expired and unequal)

    def _ended_early(self) -> bool:
        """An abandoned end the owner did not cause: the owner was seen and did
        not leave, and the score is unequal (an equal score stays abandoned, design 2). An unequal score means a
        goal was scored, so the match had live play (the design's "a goal or >= 60 s" holds)."""
        if self.owner_team is None or self.owner_left:
            return False
        own = self.scores.get(self.owner_team, 0)
        opp = max((s for t, s in self.scores.items() if t != self.owner_team), default=0)
        return own != opp

    def _presence(self) -> tuple:
        """The state that decides who was on the field: the roster and the pending leaves (id, now_s)."""
        return frozenset(self._roster.items()), frozenset(self.left.items())

    def _play(self, secs: float, overtime: bool) -> None:
        """The play seconds from the last clock reading to this one (regulation counts down, overtime
        up), added to the current presence state. A first reading or a clock that moves the wrong way adds nothing."""
        old = self.clock
        if old is None:
            self._from_start = not self.rejoined and not overtime and secs >= REGULATION_S
            return
        if overtime:
            delta = secs + (old if not self.overtime else -old)
        elif self.overtime:
            return
        else:
            delta = old - secs
        if delta <= 0:
            return
        if self.rejoined and self.phase == "countdown":
            self.phase = "live"  # Back into running play: no RoundStarted comes until the next kickoff
        self.kicked_off = True
        key = self._presence()
        if self._segments and self._segments[-1][0] == key:
            self._segments[-1][1] += delta
        else:
            self._segments.append([key, delta])

    def _team_facts(self, end_t) -> None:
        """full_seconds = play seconds with both teams at the team
        size (the most players one team had in this match); short_goal_clocks = the clocks of the opponents' goals
        scored while the OWNER team was short (a goal while only the opponent was short is
        counted normally); all_present = both teams full at the end. A leave more than
        TEARDOWN_LEAVE_S before the end is real; a later one is RL's teardown and counts as present.
        A stream that joined after kickoff cannot prove the unseen play: full_seconds None (graded as before)."""
        teardown = {pid: self.teams[pid] for pid, t in self.left.items()
                    if end_t - t <= TEARDOWN_LEAVE_S and pid in self.teams}

        def counts(key) -> dict[int, int]:
            roster, left = key
            gone = {pid for pid, t in left if end_t - t > TEARDOWN_LEAVE_S}
            out: dict[int, int] = {}
            ids = set()
            for pid, team in roster:
                ids.add(pid)
                if pid not in gone:
                    out[team] = out.get(team, 0) + 1
            for pid, team in teardown.items():
                if pid not in ids:
                    out[team] = out.get(team, 0) + 1
            return out

        states = [seg[0] for seg in self._segments] + [g[2] for g in self._goal_states] + [self._presence()]
        size = max((n for key in states for n in counts(key).values()), default=0)

        def full(key) -> bool:
            got = counts(key)
            return size > 0 and got.get(0, 0) == size and got.get(1, 0) == size

        def owner_short(key) -> bool:
            return size > 0 and self.owner_team in (0, 1) and counts(key).get(self.owner_team, 0) < size

        self.full_seconds = (int(round(sum(delta for key, delta in self._segments if full(key))))
                             if self._from_start else None)
        self.short_goal_clocks = [clock for clock, team, key in self._goal_states
                                  if team != self.owner_team and owner_short(key)]
        self.all_present = full(self._presence())

    def team_facts(self) -> dict:
        """{short, full_seconds, short_goal_clocks, all_present} of the ended match."""
        return {"short": self.short, "full_seconds": self.full_seconds,
                "short_goal_clocks": list(self.short_goal_clocks), "all_present": self.all_present}

    def _short(self, end_t) -> bool:
        """The owner's team ended with fewer players than another team, by player count only. A player
        whose PlayerLeft came more than TEARDOWN_LEAVE_S before the end is dropped; a later leave is RL's forfeit
        teardown. The owner is never dropped (the owner's PlayerLeft never reaches `left`)."""
        if self.owner_team is None:
            return False
        counts: dict[int, int] = {}
        for pid, team in self.teams.items():
            left_t = self.left.get(pid)
            if left_t is not None and end_t - left_t > TEARDOWN_LEAVE_S:
                continue
            counts[team] = counts.get(team, 0) + 1
        own = counts.get(self.owner_team, 0)
        return own < max((n for t, n in counts.items() if t != self.owner_team), default=0)

    def owner_entry(self, data: dict) -> dict | None:
        """The owner's entry in an UpdateState's Players, or None when absent."""
        for p in data.get("Players") or []:
            if isinstance(p, dict) and primary_to_player_id(p.get("PrimaryId")) in self.owner_ids:
                return p
        return None

    def _update_state(self, data: dict) -> None:
        game = data.get("Game") if isinstance(data.get("Game"), dict) else {}
        self.game_replay = bool(game.get("bReplay", False))
        if game.get("bHasWinner") is True:
            self.has_winner = True
            names = {t.get("Name"): t.get("TeamNum") for t in game.get("Teams") or [] if isinstance(t, dict)}
            winner = names.get(game.get("Winner")) if game.get("Winner") else None
            if isinstance(winner, int) and not isinstance(winner, bool):
                self.winner_team = winner
        if isinstance(data.get("Players"), list):
            self.players = [p for p in data["Players"] if isinstance(p, dict)]
            self.player_count = max(self.player_count, len(self.players))
            self._roster = {}
            for p in self.players:  # Every player seen this match, by team
                team = p.get("TeamNum")
                if p.get("PrimaryId") and isinstance(team, int) and not isinstance(team, bool):
                    self.teams[primary_to_player_id(p["PrimaryId"])] = team
                    self._roster[primary_to_player_id(p["PrimaryId"])] = team  # Who is on the field now
        if isinstance(game.get("PlaylistId"), int) and not isinstance(game.get("PlaylistId"), bool):
            self.playlist_id = game["PlaylistId"]
        for team in game.get("Teams") or []:
            if isinstance(team, dict) and isinstance(team.get("TeamNum"), int):
                self.scores[team["TeamNum"]] = int(team.get("Score") or 0)
        p = self.owner_entry(data)
        if p is not None:
            self.owner_name, self.owner_team = p.get("Name"), p.get("TeamNum")
            if isinstance(p.get("Touches"), int):
                self.touches = p["Touches"]
        self._set_clock(game.get("TimeSeconds"), game.get("bOvertime", False))

    def leave_open(self, now_s: float) -> bool:
        """The owner's PlayerLeft came at most TEARDOWN_LEAVE_S ago and no end event yet: a MatchDestroyed now is
        RL's forfeit teardown of a finished match, not the owner quitting."""
        return (self.owner_left and not self.ended_seen and self.owner_left_t is not None
                and now_s - self.owner_left_t <= TEARDOWN_LEAVE_S)

    def _is_rejoin(self, name, data: dict, now_s: float) -> bool:
        """An event of this match shows the owner in it again after a leave. A finished match never opens again
        (MatchEnded, a winner or a decided score), and neither do the events that trail a teardown."""
        if self.ended_seen:
            if not self.abandoned or not self.in_menu:
                return False
            left_t = self.destroyed_t
        elif self.owner_left:
            # The match is not torn down yet: it can still send play events and states that hold the owner for some
            # seconds, so only a new opening of the match proves the rejoin
            if name not in OPENING_EVENTS:
                return False
            left_t = self.owner_left_t
        else:
            return False
        if left_t is not None and now_s - left_t <= TEARDOWN_LEAVE_S:
            return False
        if name == "UpdateState":
            game = data.get("Game") if isinstance(data.get("Game"), dict) else {}
            return game.get("bHasWinner") is not True and self.owner_entry(data) is not None
        return name in REJOIN_EVENTS

    def _rejoin(self, name) -> None:
        """The match goes on: its end facts go, the players, goals and scores so far stay. The clock starts from the
        next reading, so the time away never counts as play, and full_seconds stays unknown."""
        self.phase = "live" if name == "UpdateState" else "countdown"
        self.rejoined = True
        self.ended_seen = self.abandoned = self.ended_early = self.short = False
        self.owner_left = self.in_menu = False
        self.owner_left_t = self.destroyed_t = None
        self.clock, self.goal_after_clock, self._from_start = None, False, False
        self.full_seconds, self.short_goal_clocks, self.all_present = None, [], True

    def feed(self, event: dict, now_s: float, wall_s: float | None = None) -> None:
        name = event.get("Event")
        data = event.get("Data") if isinstance(event.get("Data"), dict) else {}
        guid = data.get("MatchGuid")
        if name == "PlayerLeft" and self.match_guid is not None and self._is_owner_event(data):
            self.phase = "ended"  # The owner left the match (PlayerLeft may carry an empty MatchGuid)
            self.owner_left = True
            if self.owner_left_t is None:
                self.owner_left_t = now_s
            return
        if not guid:  # the solo session before a match has an empty MatchGuid: ignore it entirely
            return
        if name in END_EVENTS and normalize_guid(guid) != self.match_guid:
            return  # rev 8: only the current match's end events count (never start a new match from one)
        if normalize_guid(guid) != self.match_guid:  # a new non-empty MatchGuid (end events filtered above)
            self._reset(normalize_guid(guid))
            if name in ("MatchCreated", "MatchInitialized"):
                self.phase = "countdown"
        elif self._is_rejoin(name, data, now_s):
            self._rejoin(name)
        elif name in ("MatchCreated", "MatchInitialized"):
            return  # rev 8: repeated for the current match (seen twice in real data): changes nothing
        if self.started_wall is None and wall_s is not None:
            self.started_wall = float(wall_s)
        self._advance(now_s)
        if name == "UpdateState":
            if not self.ended_seen:
                self._update_state(data)
        elif name in ("MatchInitialized", "CountdownBegin"):
            self.phase = "countdown"
        elif name == "RoundStarted":
            self.phase = "live"
            self.kicked_off = True
        elif name == "GoalReplayStart":
            self.phase = "replay"
        elif name == "GoalReplayEnd":
            self.phase = "live"
        elif name == "PlayerLeft":
            if not self.ended_seen:  # A non-owner leave before the end (the owner's returned above)
                self.left[primary_to_player_id(data.get("PrimaryId"))] = now_s
        elif name == "PlayerJoined":
            self.left.pop(primary_to_player_id(data.get("PrimaryId")), None)  # A reconnect cancels the leave
        elif name == "GoalScored" and real_goal(data):
            if not self.ended_seen:
                team = data["Scorer"].get("TeamNum")
                if isinstance(team, int) and not isinstance(team, bool) and team in self.scores:
                    self.scores[team] += 1  # next UpdateState replaces this with the authoritative score
                    self.goal_after_clock = True
                if self.clock is not None:  # Who was on the field at this goal (judged at the end)
                    clock = self.clock + (OT_CLOCK_BASE if self.overtime else 0)
                    self._goal_states.append((int(round(clock)), team, self._presence()))
                self._goal_live(data)
                self.phase = "replay"  # live play stops at a goal; GoalReplayEnd / RoundStarted resume it
        elif name in END_EVENTS:
            if not self.ended_seen:  # rev 8: the first end event ends the match and posts exactly one card
                self.card_due = True
                winner = data.get("WinnerTeamNum")
                if name == "MatchEnded" and is_no_contest(data):
                    self.no_contest = True
                elif name == "MatchEnded" and isinstance(winner, int) and not isinstance(winner, bool):
                    self.winner_team = winner  # A forfeit can end on a tied or trailing score
                if name == "MatchDestroyed" and self.leave_open(now_s):  # Decided like ended early
                    self.owner_left = False
                self.abandoned = name != "MatchEnded" and not self.has_winner and not self._decided()
                self.ended_early = self.abandoned and self._ended_early()
                self.short = self._short(now_s)
                self._team_facts(now_s)
            self.phase = "ended"
            if name == "MatchDestroyed" and not self.in_menu:
                self.in_menu, self.destroyed_t = True, now_s
            self.ended_seen = True
        elif name == "MatchPaused":
            self.paused = True
        elif name == "MatchUnpaused":
            self.paused = False
        elif name == "ClockUpdatedSeconds":
            self._set_clock(data.get("TimeSeconds"), data.get("bOvertime", False))

    def _goal_live(self, data: dict) -> None:
        """One real goal in match order (kind is set from the owner's team at `ended`)."""
        scorer = data["Scorer"]
        assister = data.get("Assister") if isinstance(data.get("Assister"), dict) else {}
        speed = data.get("GoalSpeed")
        self.goals_live.append({
            "team": scorer.get("TeamNum"), "clock": clock_label(self.clock, self.overtime),
            "scorer": str(scorer.get("Name") or ""), "assister": str(assister.get("Name") or "") or None,
            "speed_kmh": round(float(speed), 1) if isinstance(speed, (int, float)) and not isinstance(speed, bool)
            else None})

    def sample_metrics(self, snap: dict) -> None:
        """One owner snapshot of live play (the client calls it only during live play of this match)."""
        speed = snap.get("speed")
        if speed is None or snap.get("demolished"):
            return  # owner missing from Players, or no car
        self.speed_kmh_sum += float(speed)
        self.speed_samples += 1
        self.supersonic_samples += bool(snap.get("supersonic"))

    def live_metrics(self) -> dict:
        """avg_speed (uu/s) and percent_supersonic_speed (0-100) over the live-play samples."""
        n = self.speed_samples
        if n < LIVE_METRIC_MIN_SAMPLES:
            return {"avg_speed": None, "percent_supersonic_speed": None, "samples": n}
        return {"avg_speed": round(self.speed_kmh_sum / n / KMH_PER_UU, 1),
                "percent_supersonic_speed": round(100.0 * self.supersonic_samples / n, 1), "samples": n}

    def live_goals(self) -> list[dict]:
        """This match's goals in match order, "for" / "against" from the owner's team."""
        return [{"kind": "for" if g["team"] == self.owner_team else "against",
                 **{k: g[k] for k in ("clock", "scorer", "assister", "speed_kmh")}}
                for g in self.goals_live]

    def _is_owner_event(self, data: dict) -> bool:
        """The event's player (Data.PrimaryId, Data.Player or Data.Players) is the owner."""
        found = [data] + [data.get("Player")] + list(data.get("Players") or [])
        return any(isinstance(p, dict) and primary_to_player_id(p.get("PrimaryId")) in self.owner_ids
                   for p in found)

    def is_owner(self, p) -> bool:
        """A Statfeed target / BallHit player dict is the owner (PrimaryId, else Name + TeamNum)."""
        if not isinstance(p, dict):
            return False
        if p.get("PrimaryId"):
            return primary_to_player_id(p.get("PrimaryId")) in self.owner_ids
        return _same_player(p, self.owner_name, self.owner_team)

    def overlay_phase(self, connected: bool = True) -> str:
        """"live" | "countdown" | "replay" | "menu" | "ended" | "unknown"
        (a closed socket is "unknown", never a confirmed menu; a connected socket with no match seen is "menu",
        since the Stats API sends match events as soon as a match exists)."""
        if not connected:
            return "unknown"
        if self.match_guid is None or self.in_menu:
            return "menu"
        if self.phase == "ended":
            return "ended"
        if self.phase == "countdown":
            return "countdown"
        if self.phase == "replay" or self.game_replay:
            return "replay"
        return "live"


SNAP_FIELDS = ("boost", "speed", "supersonic", "on_ground", "boosting", "demolished")


def snapshot(state: LiveState, data: dict) -> dict:
    """The owner's state at one UpdateState of live play (sample_metrics reads it): keys the Stats API omits read
    0/false; an owner missing from Players gives nulls (unknown, never 0)."""
    p = state.owner_entry(data)
    snap = {"clock": state.clock, "overtime": state.overtime}
    if p is None:
        snap.update(dict.fromkeys(SNAP_FIELDS))
        return snap

    def num(key):
        v = p.get(key)
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0

    snap.update(boost=num("Boost"), speed=num("Speed"), supersonic=p.get("bSupersonic") is True,
                on_ground=p.get("bOnGround") is True, boosting=p.get("bBoosting") is True,
                demolished=p.get("bDemolished") is True)
    return snap


# ---------- client ----------

class LiveClient:
    """Stats API client thread: connect, retry every 5 s while refused, store live events and match rows."""

    def __init__(self, owner_ids, db_path, port: int = 49124, host: str = "127.0.0.1", overlay=None,
                 on_connection=None, stream=None, find_port=None):
        self.host, self.port = host, int(port)
        self.find_port = find_port  # () -> the port to dial, asked at each try; None: always `port`
        self.db_path = str(db_path)
        self.state = LiveState(owner_ids=owner_ids)
        self.freeplay = FreePlayTracker(owner_ids=self.state.owner_ids)
        # The Stats API in full (backpost/live_stats.py tables), buffered and written in batches
        self.stats = live_stats.Collector(self.state)
        self._last_stats_move: float | None = None
        self.connected: bool | None = None
        # Offline gameplay now: the latest UpdateState has an empty MatchGuid and is not the
        # tracker's 1-player playlist-9 Free Play (exhibition, custom training, workshop)
        self.offline_gameplay = False
        self._faults = logutil.Tally()  # Every error counted per kind (type + catch and raise sites)
        self._last_update_store: float | None = None
        self.overlay = overlay  # backpost.overlay.Overlay or None: gets the match card at MatchEnded
        # The lobby's moments of a ranked match (roster, kickoff, end) go to the overlay queue
        self.lobby = None
        self.mmr_watch = None  # live_mmr.LiveMmrWatch, set by watch mode (in-memory only, never blocks live thread)
        self._mmr_guid: str | None = None
        self._mmr_owner_sent: str | None = None
        if overlay is not None and isinstance(getattr(overlay, "q", None), queue.Queue):  # a test double: no lobby
            from backpost import lobby
            self.lobby = lobby.LobbyWatch(self.state.owner_ids, overlay.q.put, db_path=self.db_path)
        self._con = None
        # Rows not yet written (a locked or failing database), oldest first, at most WRITE_QUEUE_MAX; a row whose
        # own insert fails with an error that is not an OperationalError is dropped (_try_write)
        self._pending: list[tuple] = []
        self._last_received: float | None = None
        self._in_tick = False              # inside _handle: _store only queues; the tick end writes when due
        self._flushed_in_tick = False      # _tick already ran _write_now during this tick
        self._last_flush: float | None = None  # now_s of the last tick write try
        self._last_ok = True               # the last write try passed
        self._at_once = False              # a row written at the end of its tick is queued (matches)
        self._closing = False              # shutdown asked: every tick writes its queue
        self._write_retries = 0            # retry attempts taken after an initial failed write try
        self._write_failures = 0           # flush calls that ended with rows still pending
        self._write_counts_reported = (0, 0)  # last (retries, failures) printed at close or shutdown
        self.thread: threading.Thread | None = None
        self.coach_version = coach_version()  # Read once; stamped on every ledger row
        self.on_connection = on_connection  # callable(bool) at each connect/disconnect (the RL-run tracker)
        self.on_match_end = None  # callable(LiveState) at a match's first end event (watcher's replay notice)
        # More callables(LiveState) at the same moment, after on_match_end (the journal's first-game popup); each
        # runs on its own: one that raises never stops another, the card or the event storage
        self.match_end_hooks: list = []
        # backpost.livestream.StreamWriter or None (no recording); put/mark only enqueue, never disk I/O
        self.stream = stream
        self._stream_info = {"owner_ids": sorted(self.state.owner_ids), "backpost_sha": self.coach_version,
                             "stats_port": self.port}
        # Lost matches (live thread only): the open match whose link dropped; the matches already stored as lost
        # (or refused) by this client; the open match the engine's start found (a rebuilt LiveState) and its last
        # event's epoch; the start's last match when the owner had left it (its row stands as abandoned); the epoch of
        # the open match's last event; the RL-running probe (None: opener.rl_up_or_unknown)
        self._dropped_guid: str | None = None
        self._lost_done: dict[str, str] = {}  # guid -> reason
        # The last match of a run Rocket League closed, ended or not: its LiveState stays for a rejoin, but the
        # overlay reads the menus until an event of that match comes again (else the next run stays "live", with no
        # warm debrief host, or "ended", with no journal start prompt)
        self._exited_guid: str | None = None
        # The phase overlay_phase keeps giving while a match ends, until its end message is on the overlay queue; the
        # lock makes the put and the release one step for the overlay thread
        self._held_phase: str | None = None
        self._phase_lock = threading.Lock()
        self._orphan: LiveState | None = None
        self._orphan_wall: float | None = None
        self._left: LiveState | None = None
        self._match_wall: float | None = None
        self.rl_running = None

    def start(self) -> "LiveClient":
        self.thread = threading.Thread(target=self._run, name="backpost-live", daemon=True)
        self.thread.start()
        return self

    def _report(self, where: str, exc: BaseException) -> None:
        """The first error of a kind (where + type + catch site + raise site) prints its line and the full
        traceback as sanitised `live: <where> trace | ...` lines (no status prefix, no gate marker); later errors of
        that kind are counted, with one line at the 10th, 100th, 1000th, ... and a total at session close and
        shutdown (`_report_totals`)."""
        name = type(exc).__name__
        text = logutil.message(exc)
        caught, raised = logutil.sites(exc)
        site = f"{caught} (raised {raised})" if caught else "?"
        key, count = self._faults.note(logutil.kind(where, exc), text, f"live: {where} error {name}")
        if count == 1:
            logutil.emit(f"live: {where} error {name}: {text}")
            if key == logutil.OTHER_KIND:
                logutil.emit(f"live: {where} error kinds over {self._faults.max_kinds}: later new kinds are "
                             f"counted together")
            for row in logutil.trace_lines(exc, f"live: {where} trace "):
                logutil.emit(row)
        elif logutil.milestone(count):
            logutil.emit(f"live: {where} error {name} x{count} at {site}; latest: {text}")

    def _report_totals(self) -> None:
        """One line per error kind with occurrences after its last printed line: the total and the latest message."""
        for key, count, text, label in self._faults.pending():
            parts = key.split("|")
            if key == logutil.OTHER_KIND:
                site = key
            elif len(parts) == 4 and parts[2]:
                site = f"{parts[2]} (raised {parts[3]})"
            else:
                site = "?"
            logutil.emit(f"{label} total {count} at {site}; latest: {text}")

    def _report_write_counts(self) -> None:
        """One line at session close and shutdown when write retries or failed flushes changed since the last line."""
        counts = (self._write_retries, self._write_failures)
        if counts == self._write_counts_reported:
            return
        self._write_counts_reported = counts
        print(f"live: store write retries {counts[0]}, failed flushes {counts[1]}", flush=True)

    def _set_connected(self, value: bool) -> None:
        from backpost import playback
        if playback.active():  # opener.rl_running / rl_foreground follow the fake Stats API connection
            playback.connected = bool(value)
        if value != self.connected:
            self.connected = value
            print(f"live: {'connected' if value else 'disconnected'}", flush=True)
            if self.on_connection is not None:
                try:
                    self.on_connection(value)
                except Exception as exc:
                    self._report("connection", exc)
        if not value:
            self.offline_gameplay = False
            self.freeplay.reset()

    def shutdown(self) -> None:
        """Watch-mode exit (any path): write the queued rows; reset Free Play tracking; finish the stream recording."""
        self._write_at_shutdown()
        self.freeplay.reset()
        guid = self._open_guid()
        if guid:  # Never written from this thread; the next engine start finds it (engine_restart)
            print(f"live: match {guid[:8]} open at shutdown; the next start decides", flush=True)
        if self.stream is not None:
            try:
                self.stream.stop()
            except Exception as exc:
                self._report("stream", exc)
        self._report_write_counts()
        self._report_totals()
        logutil.warn_totals()

    def _write_at_shutdown(self) -> None:
        """The queued rows are written before the exit. The live connection belongs to the live thread: while that
        thread runs it writes the queue at its next tick (every tick writes once _closing is set; a session tick
        comes at least once a second, an idle one too while rows wait), and this waits at most SHUTDOWN_WRITE_WAIT_S.
        With no live thread (never started) the queue is written here with the bounded retry."""
        self._closing = True
        thread = self.thread
        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            end = time.monotonic() + SHUTDOWN_WRITE_WAIT_S
            while (self._pending or self.stats.count) and time.monotonic() < end:
                time.sleep(0.05)
            if self._pending or self.stats.count:
                print(f"live: {len(self._pending)} row(s) not written at shutdown", flush=True)
            return
        if thread is not None and thread is not threading.current_thread():
            self._con = None  # the stopped live thread's connection cannot be used from this thread
        try:
            self._take_stats()
            if not self._flush(1 + WRITE_RETRIES):
                print(f"live: {len(self._pending)} row(s) not written at shutdown", flush=True)
        except Exception as exc:  # the exit goes on
            self._report("store", exc)

    def _run(self) -> None:
        try:
            self.repair_ledger()
        except Exception as exc:  # the repair never stops the client
            self._report("ledger repair", exc)
        try:
            self.correct_no_contest()
        except Exception as exc:  # the correction never stops the client
            self._report("no-contest correction", exc)
        try:
            self.recover_orphan()
        except Exception as exc:  # the start scan never stops the client
            self._report("lost start-scan", exc)
        while True:
            try:
                self._session()
            except Exception as exc:  # anything unexpected: report once, keep the thread alive
                self._report("client", exc)
            try:
                self._set_connected(False)
            except Exception as err:
                warn("live", err, "disconnect state")
            try:
                self.link_down()
            except Exception as exc:
                self._report("lost", exc)
            self._idle(RETRY_S)

    # ---------- lost matches (live thread only) ----------

    def _open_guid(self) -> str | None:
        """The current match's guid while it is open: seen, no end event yet, not already stored as lost."""
        st = self.state
        if st.match_guid and not st.ended_seen and st.match_guid not in self._lost_done:
            return st.match_guid
        return None

    def _rl_up(self) -> bool:
        """Rocket League runs, or the answer is unknown (opener.rl_up_or_unknown). Never raises."""
        try:
            probe = self.rl_running
            if probe is None:
                from backpost import opener
                probe = opener.rl_up_or_unknown
            return bool(probe())
        except Exception as exc:
            self._report("lost", exc)
            return True

    def link_down(self) -> None:
        """After a Stats API session ends or a connect fails. An open match whose link dropped waits for the link to
        come back (a reconnect with its MatchGuid continues it); once Rocket League is not running, the open match is
        stored as lost (game_exited) and the start's open match too (engine_restart). Its last match, ended or not,
        is remembered, so the next run's menus never read as that match."""
        guid = self._open_guid()
        if guid and self._dropped_guid != guid:
            self._dropped_guid = guid
            print(f"live: link lost in match {guid[:8]} at {scoreboard_clock(self.state.clock, self.state.overtime) or '-'}; "
                  f"waiting for it", flush=True)
        last = self.state.match_guid
        if ((last is not None and last != self._exited_guid) or self._orphan is not None) and not self._rl_up():
            self._exited_guid = last
            if self.lobby is not None:
                self.lobby.rl_closed()
            if guid:
                self._abandon("game_exited")
            if self._orphan is not None:
                self._abandon_orphan()

    def _before_event(self, ev: dict, now_s: float, wall: float) -> None:
        """Before LiveState.feed: an event of another match (a non-empty MatchGuid, not an end event, which feed
        ignores) ends the open match as lost (link_lost after a drop, owner_left after the owner's PlayerLeft, else
        superseded); the start's open match continues on its own MatchGuid (adopted) or is lost on another. The match
        that the owner had left at the start continues the same way, so LiveState decides if they joined it again."""
        raw_guid = ev["Data"].get("MatchGuid")
        if not raw_guid:
            return
        guid = normalize_guid(raw_guid)
        if guid == self._exited_guid:
            self._exited_guid = None  # A rejoin: the match's own phase counts again
        if self._orphan is not None:
            if guid == self._orphan.match_guid:
                self._adopt(self._orphan, now_s, wall)
                print(f"live: match {guid[:8]} continues after the engine start", flush=True)
                self._orphan = None
            elif ev["Event"] not in END_EVENTS:
                self._abandon_orphan()
        if self._left is not None and (guid == self._left.match_guid or ev["Event"] not in END_EVENTS):
            left, self._left = self._left, None
            if guid == left.match_guid:
                self._adopt(left, now_s, wall)
        open_guid = self._open_guid()
        if open_guid is None:
            return
        if guid == open_guid:
            self._dropped_guid = None  # the link came back to the same match
            return
        if ev["Event"] in END_EVENTS:
            return
        if self._dropped_guid == open_guid:
            reason = "link_lost"
        elif self.state.owner_left:
            reason = "owner_left"
        else:
            reason = "superseded"
        self._abandon(reason)

    def _adopt(self, st: "LiveState", now_s: float, wall: float) -> None:
        """A match rebuilt at the engine start goes on as the current one."""
        if self.state.match_guid == st.match_guid:
            return
        vars(self.state).update(vars(st))  # self.stats keeps its reference to self.state
        # The rebuilt times are stored epochs; this client's now_s is monotonic
        self.state.last_t = self.state.owner_left_t = None
        self.state.left = {}
        if st.destroyed_t is not None:
            self.state.destroyed_t = now_s - max(0.0, wall - st.destroyed_t)

    def _abandon(self, reason: str) -> None:
        """Store the open match as lost with `reason` (the current LiveState)."""
        st = self.state
        self._dropped_guid = None
        mmr_watch = getattr(self, "mmr_watch", None)
        if reason != "game_exited" and mmr_watch is not None and st.match_guid and not st.ended_seen:
            try:
                me_lost = st.owner_entry({"Players": st.players})
                owner_id_lost = (primary_to_player_id(me_lost.get("PrimaryId")) if me_lost
                                 else self._mmr_owner_sent)
                mmr_watch.on_match_end(
                    st.match_guid,
                    playlist=st.playlist_id,
                    owner_id=owner_id_lost,
                    won=None,
                    no_contest=False,
                    at=self._match_wall,
                )
                self._mmr_guid = None
            except Exception as exc:
                self._report("live_mmr", exc)
        self._lost_row(st, reason, self._match_wall)

    def _abandon_orphan(self) -> None:
        orphan, self._orphan = self._orphan, None
        if orphan is not None:
            self._lost_row(orphan, "engine_restart", self._orphan_wall)

    def _refuse(self, guid, reason: str, why: str) -> None:
        print(f"live: match {str(guid or '-')[:8]} not stored as lost ({reason}): {why}", flush=True)

    def _row_exists(self, guid: str) -> bool:
        """A matches row for the guid is stored or queued. A read error is no row (INSERT OR IGNORE still guards)."""
        if any(t == "matches" and v[0] == guid for t, v in self._pending):
            return True
        try:
            return self._db().execute("SELECT 1 FROM matches WHERE match_guid = ?", (guid,)).fetchone() is not None
        except sqlite3.Error as exc:
            self._report("lost", exc)
            return False

    def _lost_row(self, st: "LiveState", reason: str, wall: float | None) -> None:
        """Guards, then the lost match's ledger row (outcome 'abandoned', won NULL, end_reason, end_json with the
        last known clock, roster and the owner's scoreboard line) and one log line naming the reason. A refused
        match gets one line naming the guard."""
        guid = st.match_guid
        if guid:
            self._lost_done[guid] = ""  # refused; the reason once the row is queued
        if not guid:
            return self._refuse(guid, reason, "no match guid")
        if st.ended_seen:
            return self._refuse(guid, reason, "the match ended normally")
        if st.playlist_id == FREEPLAY_PLAYLIST:
            return self._refuse(guid, reason, "free play")
        if st.owner_team is None:
            return self._refuse(guid, reason, "owner not seen")
        if not st.kicked_off:
            return self._refuse(guid, reason, "no play after kickoff")
        if self._row_exists(guid):
            return self._refuse(guid, reason, "a row exists")
        team = st.owner_team
        own = st.scores.get(team, 0)
        opp = max((s for t, s in st.scores.items() if t != team), default=0)
        owner = st.owner_entry({"Players": st.players})
        player_id = primary_to_player_id(owner.get("PrimaryId")) if owner else None
        line = None if owner is None else {key.lower(): _int(owner.get(key))
                                           for key in ("Score", "Goals", "Assists", "Saves", "Shots")}
        roster = [{"name": str(p.get("Name") or ""), "team": p.get("TeamNum") if isinstance(p.get("TeamNum"), int)
                   else None, "owner": p is owner,
                   **{key.lower(): _int(p.get(key)) for key in ("Score", "Goals", "Assists", "Saves", "Shots")}}
                  for p in st.players]
        clock = scoreboard_clock(st.clock, st.overtime)
        detail = {"reason": reason, "clock": clock, "clock_s": st.clock, "overtime": st.overtime,
                  "owner_team": team, "owner_left": st.owner_left, "line": line, "roster": roster}
        when = (datetime.fromtimestamp(wall, timezone.utc) if wall is not None
                else _ledger_now().astimezone(timezone.utc))
        ended_at = when.isoformat(timespec="seconds")
        started_at = _started_iso(st.started_wall, when)
        mode = _mode_for(st.playlist_id, st.player_count)
        self._put(("matches", (guid, ended_at, mode, st.playlist_id, own, opp, None,
                               "abandoned", self.coach_version, player_id, reason, json.dumps(detail),
                               started_at)))
        self._lost_done[guid] = reason
        print(f"live: match lost {guid[:8]} ({reason}): {own}-{opp} at {clock or '-'}, playlist {st.playlist_id}",
              flush=True)

    def recover_orphan(self) -> None:
        """Engine start: the newest MatchGuid with live events in the last ORPHAN_LOOKBACK_S is rebuilt from its stored
        events (a fresh LiveState fed in received_at order) when it has no matches row. A match that ended there needs
        nothing; an open one waits: its own MatchGuid continues it, another match or Rocket League gone stores it as
        lost (engine_restart). A match that the owner left is rebuilt and waits too, with its row stored (abandoned, or
        a win or a loss by the score of that moment): they can join it again, and its end then replaces that row."""
        con = self._db()
        # Older owner rows hold naive ISO text in received_at; SQLite sorts any text above every number
        row = con.execute(
            f"SELECT match_guid, MAX({_RECEIVED_EPOCH}) FROM live_events WHERE {_RECEIVED_EPOCH} > ? "
            "AND match_guid != '' GROUP BY match_guid ORDER BY 2 DESC LIMIT 1",
            (time.time() - ORPHAN_LOOKBACK_S,)).fetchone()
        if row is None or row[1] is None:
            return
        guid = normalize_guid(row[0])
        stored = con.execute("SELECT end_reason FROM matches WHERE REPLACE(UPPER(match_guid), '-', '') = ?",
                             (guid,)).fetchone()
        # A row with an end_reason needs no help: the normal end of its match replaces it (db.insert_match)
        if stored is not None and stored[0] is not None:
            return
        state, started_t, _ = self._rebuild(con, row[0])
        if state.match_guid != guid:
            return
        if started_t is not None:
            state.started_wall = started_t
        if stored is not None:
            if not state.ended_seen or (state.abandoned and state.in_menu):
                state.card_due = False  # The end that the stored row holds: its card is long shown
                self._left = state
            return
        if state.ended_seen:
            return
        self._orphan, self._orphan_wall = state, float(row[1])
        print(f"live: match {guid[:8]} was open at the engine start "
              f"({scoreboard_clock(state.clock, state.overtime) or '-'})", flush=True)

    def _rebuild(self, con, raw_guid: str) -> tuple["LiveState", float | None, float | None]:
        """A fresh LiveState fed the match's stored Stats API events in received_at order (rows with an unreadable
        stamp or payload left out; legacy rows with no source count as Stats API unless their event is Backpost*),
        the received_at of its first fed row, and the received_at of the end event that stands (the first one, or the
        first after a rejoin; None when absent)."""
        state = LiveState(owner_ids=self.state.owner_ids)
        started_t = None
        ended_t = None
        for received, event, data in con.execute(
                f"SELECT {_RECEIVED_EPOCH}, event, data FROM live_events WHERE match_guid = ? "
                f"AND COALESCE(source, 'stats_api') = 'stats_api' AND event NOT LIKE 'Backpost%' "
                f"AND {_RECEIVED_EPOCH} IS NOT NULL ORDER BY 1, rowid", (raw_guid,)).fetchall():
            try:
                payload = json.loads(data)
            except (TypeError, ValueError):  # silent: an unreadable stored row adds nothing
                continue
            if isinstance(payload, dict):
                t = float(received)
                if started_t is None:
                    started_t = t
                state.feed({"Event": event, "Data": payload}, t, t)
                if not state.ended_seen:
                    ended_t = None  # A rejoin: the match's own end is a later one
                elif ended_t is None:
                    ended_t = t
        return state, started_t, ended_t

    def _start_repair(self, name: str, once) -> int:
        """Run a repair of the engine start. An OperationalError (a lock: the start has other writers) gets up to
        WRITE_RETRIES more tries, WRITE_BACKOFF_S apart, each from the first read on: the other writer can have changed
        the rows. After the last one, and after any other error, the next start tries again."""
        for attempt in range(2, 2 + WRITE_RETRIES):
            try:
                return once()
            except sqlite3.OperationalError as exc:
                print(f"live: {name} waits, try {attempt} of {1 + WRITE_RETRIES} ({type(exc).__name__}: {exc})",
                      flush=True)
            time.sleep(WRITE_BACKOFF_S)
        return once()

    def repair_ledger(self) -> int:
        """Engine start: every match with a stored end event (END_EVENTS) and no matches row gets its ledger
        row, rebuilt from its stored events (_rebuild) with the outcome _ledger gives (ledger_outcome) and ended_at
        at its first end event. Matches played before the ledger existed (2026-10-05) had none. A match with any
        matches row (normal or lost) is never touched; a rebuilt match whose owner was never seen gets no row, as in
        _ledger. Idempotent (insert_match is INSERT OR IGNORE). A closed 'empty' run that now holds a match goes back
        to 'analysing' in the same commit (_reopen_empty_runs); any error rolls both back. A busy database gets more
        tries (_start_repair). Returns the rows written."""
        return self._start_repair("ledger repair", self._repair_ledger_once)

    def _repair_ledger_once(self) -> int:
        con = self._db()
        stored = {normalize_guid(g) for (g,) in con.execute(
            "SELECT match_guid FROM matches WHERE match_guid IS NOT NULL").fetchall()}
        marks = ", ".join("?" * len(END_EVENTS))
        candidates = [g for (g,) in con.execute(
            f"SELECT DISTINCT match_guid FROM live_events WHERE event IN ({marks}) AND match_guid != '' "
            "ORDER BY match_guid", END_EVENTS).fetchall() if g and normalize_guid(g) not in stored]
        rows = []
        for raw in candidates:
            guid = normalize_guid(raw)
            if guid in stored:  # two stored spellings of one guid
                continue
            st, started_t, ended_t = self._rebuild(con, raw)
            if st.match_guid != guid or ended_t is None or st.owner_team is None:
                continue
            own, opp, won, outcome = ledger_outcome(st)
            ended = datetime.fromtimestamp(ended_t, timezone.utc)
            ended_at = ended.isoformat(timespec="seconds")
            started_at = _started_iso(started_t, ended)
            owner = st.owner_entry({"Players": st.players})
            player_id = primary_to_player_id(owner.get("PrimaryId")) if owner else None
            rows.append((guid, ended_at, _mode_for(st.playlist_id, st.player_count), st.playlist_id, own, opp,
                         won, outcome, self.coach_version, player_id, None, None, started_at))
            stored.add(guid)
        if not rows:
            return 0
        from backpost import db
        try:
            for values in rows:
                db.insert_match(con, *values)
            reopened = _reopen_empty_runs(con, [values[1] for values in rows])
            con.commit()
        except Exception:  # Not only a database error: no write stays open on the live connection
            con.rollback()
            raise
        for values in rows:
            print(f"live: ledger repair {values[0][:8]}: {values[7]} {values[4]}-{values[5]}, ended {values[1]}",
                  flush=True)
        for sid in reopened:
            print(f"live: ledger repair: run {sid} holds a match now; judged again", flush=True)
        return len(rows)

    def correct_no_contest(self) -> int:
        """Engine start, once per database (NO_CONTEST_CORRECTED_KEY): a saved win or loss whose stored end event
        names no contest gets the result that the live watcher gives such a match (ledger_outcome): abandoned, with no
        winner. An older version saved it as a win or a loss. The first stored MatchEnded of a match decides, also
        when a PodiumStart or a MatchDestroyed is stored before it; a match with no stored MatchEnded stays as it is.
        The score, the replay and the events stay. A run left with no match is 'empty' (_close_runs_left_empty). The
        rows, the runs and the mark are one commit: any error rolls all back. A busy database gets more tries
        (_start_repair). Returns the rows changed."""
        return self._start_repair("no-contest correction", self._correct_no_contest_once)

    def _correct_no_contest_once(self) -> int:
        con = self._db()
        if con.execute("SELECT 1 FROM meta WHERE key = ?", (NO_CONTEST_CORRECTED_KEY,)).fetchone():
            return 0
        first: dict[str, bool] = {}
        for raw, data in con.execute(
                "SELECT match_guid, data FROM live_events WHERE event = 'MatchEnded' AND match_guid != '' "
                f"AND COALESCE(source, 'stats_api') = 'stats_api' ORDER BY {_RECEIVED_EPOCH}, rowid").fetchall():
            try:
                payload = json.loads(data)
            except (TypeError, ValueError) as exc:  # This event decides nothing: the saved result stays
                print(f"live: no-contest correction {normalize_guid(raw)[:8]}: unreadable end event "
                      f"{type(exc).__name__}", flush=True)
                continue
            first.setdefault(normalize_guid(raw), is_no_contest(payload))
        rows = [row for row in con.execute(
            "SELECT id, match_guid, ended_at, outcome, own_score, opp_score FROM matches "
            "WHERE outcome IN ('win', 'loss') AND match_guid IS NOT NULL ORDER BY id").fetchall()
            if first.get(normalize_guid(row[1]))]
        try:
            con.executemany("UPDATE matches SET outcome = 'abandoned', won = NULL WHERE id = ?",
                            [row[:1] for row in rows])
            emptied = _close_runs_left_empty(con, [row[2] for row in rows])
            con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, '1')", (NO_CONTEST_CORRECTED_KEY,))
            con.commit()
        except Exception:  # Not only a database error: no write stays open on the live connection
            con.rollback()
            raise
        for _, guid, ended_at, outcome, own, opp in rows:
            print(f"live: no-contest correction {normalize_guid(guid)[:8]}: {outcome} {own}-{opp} is abandoned, "
                  f"ended {ended_at}", flush=True)
        for sid in emptied:
            print(f"live: no-contest correction: run {sid} holds no match now", flush=True)
        return len(rows)

    def _idle(self, seconds: float) -> None:
        """Between sessions (Rocket League closed, Stats API off): one empty tick per second on this thread while
        rows wait to flush or Free Play is active, else sleep the full interval."""
        end = time.monotonic() + seconds
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return
            busy = bool(self._pending or self.stats.count or self.freeplay._last_state is not None)
            time.sleep(min(1.0, left) if busy else left)
            try:
                self._handle(None, time.monotonic())
            except Exception as exc:
                self._report("message", exc)

    def _session(self) -> None:
        from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidURI
        from websockets.sync.client import connect

        if self.find_port is not None:
            self.port = self._stream_info["stats_port"] = self.find_port()
        try:
            ws = connect(f"ws://{self.host}:{self.port}/", open_timeout=RETRY_S, proxy=None, ping_interval=None, max_size=None,
                         compression=None)
        except (OSError, TimeoutError, InvalidHandshake, InvalidURI):  # silent: game closed or API off: retry
            return  # game closed or Stats API off: retry later
        with ws:
            self._set_connected(True)
            self._stream_mark("open")
            try:
                while True:
                    try:
                        raw = ws.recv(timeout=1.0)
                    except TimeoutError:  # silent: no message within a second: poll again
                        raw = None
                    except ConnectionClosed:  # silent: the game closed the socket: reconnect
                        return
                    mono = time.monotonic()  # The recorded t is the engine's now_s
                    wall = time.time()
                    try:
                        self._handle(raw, mono)
                    except Exception as exc:
                        self._report("message", exc)
                    if raw is not None and self.stream is not None:
                        self._stream_put(raw, mono, wall)
            finally:
                try:  # A disconnect writes the queue and the buffered stats rows with bounded retries
                    self._take_stats()
                    if not self._write_now(time.monotonic(), tries=1 + WRITE_RETRIES):
                        print(f"live: {len(self._pending)} row(s) not written at close after {1 + WRITE_RETRIES} tries",
                              flush=True)
                except Exception as exc:
                    self._report("store", exc)
                self._stream_mark("close")
                self._report_write_counts()
                self._report_totals()  # Session close: the totals of repeated errors

    def _stream_put(self, raw, mono: float, wall: float) -> None:
        """Hand the raw message and the state after _handle to the stream writer (enqueue only)."""
        st = self.state
        try:
            self.stream.put(raw, mono, wall, StreamState(st.match_guid, st.playlist_id, st.owner_team is not None,
                                                         st.ended_seen, self._stream_info))
        except Exception as exc:
            self._report("stream", exc)

    def _stream_mark(self, kind: str) -> None:
        if self.stream is not None:
            try:
                self.stream.mark(kind, time.monotonic(), time.time())
            except Exception as exc:
                self._report("stream", exc)

    def overlay_phase(self) -> str:
        """Phase for the overlay (read from other threads). A connected socket after Rocket League closed on a
        match, ended or not, is the menus until that match's events come again. A match that ends keeps its phase
        until its end message is queued, so the overlay never sees the end without the match to show."""
        with self._phase_lock:
            connected = bool(self.connected)
            if connected and self._held_phase is not None:
                return self._held_phase
            exited = self._exited_guid
            if connected and exited is not None and self.state.match_guid == exited:
                return "menu"
            return self.state.overlay_phase(connected)

    def freeplay_snapshot(self) -> FreePlaySnapshot:
        snap = self.freeplay.snapshot()
        return replace(snap, offline_gameplay=True) if self.offline_gameplay else snap

    def in_freeplay(self) -> bool:
        """Free Play now (read from the replay fetch thread; plain attribute reads): an empty-guid Free Play
        session, or a MatchGuid whose playlist is 9 or not known yet (unknown blocks the fetcher, never drops)."""
        if not self.connected:
            return False
        if self.freeplay.snapshot().session_id is not None:
            return True
        st = self.state
        return (st.match_guid is not None and not st.in_menu
                and (st.playlist_id is None or st.playlist_id == FREEPLAY_PLAYLIST))

    # ---------- storage (live thread only) ----------

    def _db(self):
        """The live connection, opened lazily; a locked schema/connect raises sqlite3.OperationalError after at
        most LIVE_BUSY_TIMEOUT_MS, and the next flush opens it again."""
        if self._con is None:
            from backpost import db
            con = db.connect(self.db_path, timeout=LIVE_BUSY_TIMEOUT_MS / 1000)
            con.execute(f"PRAGMA busy_timeout = {LIVE_BUSY_TIMEOUT_MS}")
            self._con = con
        return self._con

    def _band_ref(self, playlist, owner=None):
        """The own-band reference the overlay's live rows are judged against (None: GC fallback), of the account of
        `owner` (the owner's Players entry); read here because the overlay process holds no database connection."""
        try:
            from backpost import debrief_ui
            player_id = primary_to_player_id(owner.get("PrimaryId")) if owner else None
            return debrief_ui.band_reference(self._db(), playlist, player_id)
        except Exception as exc:  # a locked database never stops the live sheet: GC fallback
            self._report("band ref", exc)
            return None

    def _received_at(self) -> float:
        """Sub-second epoch seconds, strictly increasing per client (so the dedupe key never collides)."""
        t = time.time()
        if self._last_received is not None and t <= self._last_received:
            t = self._last_received + 1e-4
        self._last_received = t
        return t

    def _try_write(self) -> bool:
        """One try: open the connection if needed and insert every queued row (("live_events" | "matches" |
        "live_stats", values)) in one transaction. Each insert is skipped when its dedupe key is already
        stored, so a retry never writes a row twice. Any failed try is rolled back. An OperationalError (a lock, a
        full disk, a disk I/O error: often passing) or any error of the connect or the commit keeps every row
        queued; any other error of one row's insert (a database error, a value that does not bind) drops that row
        alone with one line, and the next try writes the rest."""
        from backpost import db
        at = None  # the index of the queued row being inserted
        try:
            con = self._db()
            for at, (table, values) in enumerate(self._pending):
                {"live_events": db.insert_live_event, "matches": db.insert_match,
                 "live_stats": live_stats.insert_batch}[table](con, *values)
            at = None
            con.commit()
        except (sqlite3.Error, ValueError, OverflowError) as exc:
            if self._con is not None:
                try:
                    self._con.rollback()
                except sqlite3.Error:  # silent: cleanup: rollback
                    pass
            if at is None or isinstance(exc, sqlite3.OperationalError):
                self._report("store", exc)
            else:
                table = self._pending.pop(at)[0]
                self._report(f"store ({table} row dropped)", exc)
            return False
        except BaseException:
            if self._con is not None:
                try:
                    if self._con.in_transaction:
                        self._con.rollback()
                except sqlite3.Error:  # silent: cleanup: rollback
                    pass
            raise
        self._pending = []
        return True

    def _flush(self, tries: int = 1) -> bool:
        """Write the queue: up to `tries` attempts, WRITE_BACKOFF_S apart. Counts retries taken and flushes that
        end with rows still pending. True when the queue is empty afterwards."""
        for attempt in range(tries):
            if not self._pending:
                return True
            if attempt > 0:
                self._write_retries += 1
            if self._try_write() or not self._pending:
                return True
            if attempt + 1 < tries:
                time.sleep(WRITE_BACKOFF_S)
        self._write_failures += 1
        return False

    def _queue(self, row: tuple) -> None:
        """Queue one row; beyond WRITE_QUEUE_MAX the oldest non-matches rows are dropped (live_events first,
        then other non-matches rows). A matches row is never evicted."""
        self._pending.append(row)
        dropped = 0
        while len(self._pending) > WRITE_QUEUE_MAX:
            i = next((n for n, r in enumerate(self._pending) if r[0] == "live_events"), None)
            if i is None:
                i = next((n for n, r in enumerate(self._pending) if r[0] != "matches"), None)
            if i is None:
                break
            self._pending.pop(i)
            dropped += 1
        if dropped:
            print(f"live: write queue full, {dropped} oldest row(s) dropped", flush=True)

    def _put(self, row: tuple) -> None:
        """Inside a tick: queue only (the tick end writes when due; a matches row makes it due). Outside a tick (a
        direct call): write the queue and this row now, with the bounded retry (rollback, up to 3 retries 0.5 s
        apart)."""
        self._queue(row)
        if row[0] == "matches":
            self._at_once = True
        if not self._in_tick and self._flush(1 + WRITE_RETRIES):
            self._at_once = False

    def _write_due(self, now_s: float) -> bool:
        """Rows are queued and this tick writes them: WRITE_GAP_S after the last try, at once for a matches row
        unless the last try failed (a held lock is then not tried on every tick), and on every tick after
        shutdown."""
        if not self._pending:
            return False
        return self._closing or (self._at_once and self._last_ok) or self._gap_passed(now_s)

    def _gap_passed(self, now_s: float) -> bool:
        """WRITE_GAP_S has passed since the last tick write try (or there was none)."""
        last = self._last_flush
        return last is None or now_s < last or now_s - last >= WRITE_GAP_S - 1e-6

    def _write_now(self, now_s: float, tries: int = 1) -> bool:
        """Write the whole queue in up to `tries` attempts (nothing when it is empty). True when empty afterwards."""
        if not self._pending:
            return True
        self._last_flush = now_s
        self._at_once = False
        self._last_ok = self._flush(tries)
        return self._last_ok

    def _store(self, guid, event: str, data: dict, source: str | None = None) -> None:
        """One live_events row with its source (stats_api | capture | backpost) and a sub-second received_at."""
        if source is None:
            source = "backpost" if event.startswith("Backpost") else "stats_api"
        self._put(("live_events", (str(guid), self._received_at(), event, json.dumps(data), source)))

    def _handle(self, raw, now_s: float) -> None:
        """One websocket tick (an event, or None after a 1 s recv timeout). Its rows are queued; at the end the
        queue is written in one transaction with a single try when due (_write_due: at most once per WRITE_GAP_S),
        so an ordinary tick never waits more than LIVE_BUSY_TIMEOUT_MS on a lock. Shutdown ticks use the bounded
        retry."""
        self._in_tick = True
        self._flushed_in_tick = False
        try:
            self._tick(raw, now_s)
        finally:
            self._in_tick = False
            if self._write_due(now_s) and not (self._closing and self._flushed_in_tick):
                self._write_now(now_s, tries=1 + WRITE_RETRIES if self._closing else 1)

    def _tick(self, raw, now_s: float) -> None:
        if raw is not None:
            ev = decode(raw)
            self.freeplay.feed(ev["Event"], ev["Data"], now_s)
            if ev["Event"] == "UpdateState":
                data = ev["Data"]
                game = data.get("Game") if isinstance(data.get("Game"), dict) else {}
                self.offline_gameplay = not data.get("MatchGuid") and not (
                    game.get("PlaylistId") == FREEPLAY_PLAYLIST and len(data.get("Players") or []) == 1)
            elif ev["Data"].get("MatchGuid") or ev["Event"] in ("MatchCreated", "MatchDestroyed"):
                self.offline_gameplay = False
            wall = time.time()
            try:
                self._before_event(ev, now_s, wall)  # An event of another match ends the open one as lost
            except Exception as exc:  # a lost-match write never stops event storage
                self._report("lost", exc)
            self._held_phase = self.overlay_phase()
            self.state.feed(ev, now_s, wall)
            if not self.state.card_due and not self.state.leave_open(now_s):
                self._held_phase = None
            mmr_watch = getattr(self, "mmr_watch", None)
            if mmr_watch is not None and self.state.match_guid:
                try:
                    if self.state.match_guid != self._mmr_guid:
                        self._mmr_owner_sent = None
                    me_now = self.state.owner_entry({"Players": self.state.players})
                    owner_id_now = primary_to_player_id(me_now.get("PrimaryId")) if me_now else self._mmr_owner_sent
                    if not self.state.ended_seen and (
                        self.state.match_guid != self._mmr_guid
                        or owner_id_now != self._mmr_owner_sent
                    ):
                        mmr_watch.on_match_start(self.state.match_guid, owner_id=owner_id_now, at=wall)
                        self._mmr_guid = self.state.match_guid
                        self._mmr_owner_sent = owner_id_now
                except Exception as exc:  # live MMR never stops event storage
                    self._report("live_mmr", exc)
            lobby_watch = getattr(self, "lobby", None)  # None: no overlay (or a test's bare client)
            if lobby_watch is not None:
                try:
                    lobby_watch.feed(ev["Event"], ev["Data"], now_s)
                except Exception as exc:  # the lobby never stops event storage
                    self._report("lobby", exc)
            if ev["Data"].get("MatchGuid") and normalize_guid(ev["Data"]["MatchGuid"]) == self.state.match_guid:
                self._match_wall = wall  # the lost row's ended_at: the match's last event
            try:
                self.stats.feed(ev, now_s, self._received_at)
            except Exception as exc:  # the full-stats store never stops event storage
                self._report("live stats", exc)
            guid = ev["Data"].get("MatchGuid")
            if guid:
                if ev["Event"] != "UpdateState":
                    self._store(guid, ev["Event"], ev["Data"])
                elif self._last_update_store is None or now_s - self._last_update_store >= UPDATE_STORE_GAP_S:
                    self._last_update_store = now_s
                    self._store(guid, ev["Event"], ev["Data"])
            if (ev["Event"] == "UpdateState" and guid and self.state.live() and not self.state.ended_seen
                    and normalize_guid(guid) == self.state.match_guid):
                self.state.sample_metrics(snapshot(self.state, ev["Data"]))  # the full-rate stream
            if self.state.card_due:  # first end event, including a decided match without MatchEnded
                self.state.card_due = False
                # Count the match before disk writes and hooks so an off-thread Launch.log poll sees it open.
                mmr_watch = getattr(self, "mmr_watch", None)
                if mmr_watch is not None and self.state.match_guid:
                    try:
                        me_end = self.state.owner_entry({"Players": self.state.players})
                        owner_id_end = (primary_to_player_id(me_end.get("PrimaryId")) if me_end
                                        else self._mmr_owner_sent)
                        won_val = ledger_outcome(self.state)[2] if self.state.owner_team is not None else None
                        won = True if won_val == 1 else False if won_val == 0 else None
                        if won and self.state.abandoned and self.state.owner_left_t is not None:
                            # Ahead when the owner left with no MatchEnded: leaving can cost MMR, so the result
                            # is unknown until Launch.log settles it. Trailing remains a loss (own-team forfeit).
                            won = None
                        mmr_watch.on_match_end(
                            self.state.match_guid,
                            playlist=self.state.playlist_id,
                            owner_id=owner_id_end,
                            won=won,
                            no_contest=self.state.no_contest,
                            at=wall,
                        )
                        self._mmr_guid = None
                    except Exception as exc:
                        self._report("live_mmr", exc)
                try:
                    self._ledger()
                except Exception as exc:  # the ledger never stops event storage or the card
                    self._report("ledger", exc)
                # The hooks read the database: the queue (the ledger row, the stats batch) is written first with
                # bounded retries so a brief concurrent write lock does not drop the pre-hook flush
                try:
                    self._move_stats(now_s)
                    self._flushed_in_tick = True
                    if not self._write_now(now_s, tries=1 + WRITE_RETRIES):
                        print(f"live: {len(self._pending)} row(s) not written at match end after "
                              f"{1 + WRITE_RETRIES} tries", flush=True)
                except Exception as exc:  # a failed write never stops the hooks or the card
                    self._report("store", exc)
                for hook in [self.on_match_end, *getattr(self, "match_end_hooks", ())]:
                    if hook is None:
                        continue
                    try:
                        hook(self.state)
                    except Exception as exc:
                        self._report("match end", exc)
                if self.overlay is not None:
                    try:
                        from backpost import overlay
                        card = overlay.match_card(self.state)
                        try:
                            me = self.state.owner_entry({"Players": self.state.players})
                            line = None if me is None else {
                                key.lower(): int(me.get(key) or 0)
                                for key in ("Score", "Goals", "Assists", "Saves", "Shots")}
                            ended = {
                                "result": str(card[0]), "owner_team": self.state.owner_team,
                                "match_guid": normalize_guid(self.state.match_guid),
                                "own": self.state.scores.get(self.state.owner_team, 0),
                                "opp": max((score for team, score in self.state.scores.items()
                                            if team != self.state.owner_team), default=0),
                                "won": ledger_outcome(self.state)[2],  # 1, 0 or None, as the match list stores it
                                "playlist": self.state.playlist_id,
                                "mode": _mode_for(self.state.playlist_id, self.state.player_count),
                                "overtime": self.state.overtime and not self.state.ended_early,
                                # An ended-early match gets its live report like a normal end
                                "abandoned": (self.state.no_contest
                                              or (self.state.abandoned and not self.state.ended_early)),
                                "no_contest": self.state.no_contest,
                                "ended_early": self.state.ended_early,
                                **self.state.team_facts(),  # The team facts
                                "ended_at": self._received_at(), "line": line,
                                "live_metrics": self.state.live_metrics(), "goals": self.state.live_goals(),
                                "band_ref": self._band_ref(self.state.playlist_id, me),
                            }
                            with self._phase_lock:
                                self.overlay.q.put(("ended", ended))
                                self._held_phase = None
                        except Exception as exc:
                            self._report("ended", exc)
                    except Exception as exc:
                        self._report("overlay", exc)
                self._held_phase = None  # Also with no overlay or a message that failed
        else:
            if not self.state.leave_open(now_s):
                self._held_phase = None
            self.freeplay.feed(None, {}, now_s)
        self._move_stats(now_s)

    def _move_stats(self, now_s: float) -> None:
        """The buffered live_stats rows go to the write queue as one batch row when this tick writes anyway
        (_write_due), at the match's end, or STATS_BATCH_S after the last batch once the write gap has passed too (so
        the batch is written in this tick and a write never holds two batches); else they wait."""
        if not self.stats.count:
            return
        last = self._last_stats_move
        if (self._closing or self._write_due(now_s) or self.state.ended_seen
                or (self._gap_passed(now_s)
                    and (last is None or now_s < last or now_s - last >= live_stats.STATS_BATCH_S))):
            self._take_stats(now_s)

    def _take_stats(self, now_s: float | None = None) -> None:
        """The buffered live_stats rows go to the write queue as one batch row (nothing when none is buffered)."""
        if not self.stats.count:
            return
        if now_s is not None:
            self._last_stats_move = now_s
        self._queue(("live_stats", (self.stats.take(),)))

    def _ledger(self) -> None:
        """Queue the ended match's ledger row, its scores and outcome by ledger_outcome. A match whose owner was never
        seen has no row. After a rejoin the row replaces the one that the owner's leave stored."""
        st = self.state
        if not st.match_guid or st.owner_team is None:
            return
        own, opp, won, outcome = ledger_outcome(st)
        mode = _mode_for(st.playlist_id, st.player_count)
        lost = self._lost_done.pop(st.match_guid, None)
        if lost is None:
            try:
                found = self._db().execute("SELECT end_reason FROM matches WHERE match_guid = ?",
                                           (st.match_guid,)).fetchone()
                lost = found[0] if found else None
            except sqlite3.Error:  # silent: a locked read; the insert below reports a locked database
                lost = None
        if lost:  # The normal row replaces the lost one (db.insert_match)
            print(f"live: match {st.match_guid[:8]} ended normally after its lost mark ({lost}): "
                  f"the normal row replaces it", flush=True)
        owner = st.owner_entry({"Players": st.players})  # The owner id seen (None: not in Players)
        player_id = primary_to_player_id(owner.get("PrimaryId")) if owner else None
        # UTC ISO '+00:00' (old naive and local-offset rows stay readable through
        # timeutil.parse_stored)
        ended = _ledger_now().astimezone(timezone.utc)
        ended_at = ended.isoformat(timespec="seconds")
        started_at = _started_iso(st.started_wall, ended)
        self._put(("matches", (st.match_guid, ended_at, mode, st.playlist_id, own, opp, won, outcome,
                               self.coach_version, player_id, None, None, started_at, st.rejoined)))
        # The one live row of the team facts the replay pass reads (debrief.match_teams)
        self._store(st.match_guid, SHORT_EVENT, {"MatchGuid": st.match_guid, **st.team_facts()}, "backpost")


def start(cfg, db_path, overlay=None, on_connection=None, stream=None) -> LiveClient:
    """Start the live client thread for watch mode (config live), on the port of the game's Stats API;
    `on_connection(bool)` runs at each connect/disconnect (the watcher's RL-run tracker); `stream` the
    backpost.livestream.StreamWriter or None."""
    from backpost import app_settings
    return LiveClient(cfg.player_ids, db_path, port=getattr(cfg, "stats_port", 49124), overlay=overlay,
                      on_connection=on_connection, stream=stream,
                      find_port=lambda: app_settings.game_stats_port(cfg)).start()
