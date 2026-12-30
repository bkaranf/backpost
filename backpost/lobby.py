"""The lobby overlay. At the start of a ranked match both teams show over the game with the owner's own history
with each player; it hides at kickoff (setting) and a chord or a controller button shows or hides it during the match.

Three parts, one per thread:
- LobbyWatch (the live client's thread) reads the Stats API events and says when a ranked match has its roster
  ("match"), when it kicked off ("kickoff") and when it ended ("end"). It posts ("lobby", {...}) on the overlay queue.
- LobbyView (the overlay thread) holds what shows: it starts the numbers read, follows the settings (read fresh from
  config.yaml), the kickoff hide, the chord and the button, and sends {"op": "lobby", ...} to the overlay host
  (backpost/debriefwin.py draws the "lobby" surface, ui/src/surfaces/Lobby.tsx).
- numbers() (a short worker thread) reads the owner's history from backpost.db, read-only: per other player the games
  with and against the owner, the W-L in each and the last meeting; for the owner the record of this session (the
  open Rocket League run, as on the other pages). No network, no tracker site, no
  PsyNet while the game runs.
- PadPoll (its own thread, only while a ranked match is on) reads the controller button by XInput.

Measured on sample matches: the first UpdateState of a match has an empty Players list; a full roster
arrives a median 9.3 s (min 7.0 s) before RoundStarted. Stats only: no advice words anywhere.

Gone before the countdown shows 1: the first CountdownBegin of a match starts the kickoff
countdown; RoundStarted ("Go") follows about 4.0 s later (measured). No event marks the digits, so the lobby
fades out over COUNTDOWN_FADE_S from COUNTDOWN_HIDE_AT_S after CountdownBegin and is gone at +1.75 s, before the
earliest "1" (+2.0 s). RoundStarted stays the backstop hide. A lobby first known at the countdown is not shown.
"""
from __future__ import annotations

import ctypes
import inspect
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone

from backpost.logutil import warn
from backpost.report_fmt import PLAYLIST_MODES, playlist_label

RANKED_PLAYLISTS = frozenset({10, 11, 13})  # matches.RANKED_PLAYLISTS (a test pins that they agree)
_RANKED_SQL = ",".join(str(p) for p in sorted(RANKED_PLAYLISTS))
TEAM_SIZE = {pid: int(PLAYLIST_MODES[pid][0]) for pid in RANKED_PLAYLISTS}  # 10: 1, 11: 2, 13: 3
REGULATION_S = 300  # Game.TimeSeconds before the first kickoff; less means the match already ran (a rejoin)
END_EVENTS = ("MatchEnded", "PodiumStart", "MatchDestroyed")  # live.END_EVENTS

# The controller buttons the lobby, sheet, and report may use (all 14 digital XInput wButtons masks; not the analog
# triggers) and their names on Settings. Default is "off" ("Not set"), so no button acts for a user who never opens
# Settings. Every digital button also reaches Rocket League (XInput is read-only).
PADS = {
    "off": (0, "Not set"),
    "l3": (0x0040, "Left stick press"),
    "r3": (0x0080, "Right stick press"),
    "back": (0x0020, "View button"),
    "start": (0x0010, "Menu button"),
    "a": (0x1000, "A"),
    "b": (0x2000, "B"),
    "x": (0x4000, "X"),
    "y": (0x8000, "Y"),
    "lb": (0x0100, "LB"),
    "rb": (0x0200, "RB"),
    "dpad_up": (0x0001, "D-pad Up"),
    "dpad_down": (0x0002, "D-pad Down"),
    "dpad_left": (0x0004, "D-pad Left"),
    "dpad_right": (0x0008, "D-pad Right"),
}
DEFAULT_PAD = "off"
PAD_ALIASES = {"not set": "off", "not_set": "off", "view": "back", "menu": "start"}
PAD_CAPS = {
    "l3": "Left stick press", "r3": "Right stick press", "back": "View", "start": "Menu",
    "a": "A", "b": "B", "x": "X", "y": "Y", "lb": "LB", "rb": "RB",
    "dpad_up": "D-Up", "dpad_down": "D-Down", "dpad_left": "D-Left", "dpad_right": "D-Right",
}
BAD_PAD = "Pick a controller button from the list."  # The save answer's refusal of an unknown button
CAPTURE_TIMEOUT_S = 10.0
RECORDS_SCOPES = ("all_time", "session", "hidden")
DEFAULT_RECORDS = "all_time"
DEFAULT_SETTINGS = {"on": True, "hide_at_kickoff": True, "pad": DEFAULT_PAD,
                    "sheet_pad": DEFAULT_PAD, "records": DEFAULT_RECORDS}


def normalize_records(value) -> str:
    """Canonical key in RECORDS_SCOPES for lobby_records; missing, boolean, or unknown falls back to all_time."""
    if isinstance(value, str):
        key = value.strip().lower()
        if key in RECORDS_SCOPES:
            return key
    return DEFAULT_RECORDS


def normalize_pad(value) -> str | None:
    """Canonical key in PADS for a button name (accepts "off", "Not set", aliases), or None when invalid."""
    if value is False:
        return DEFAULT_PAD
    key = str(value or "").strip().lower()
    key = PAD_ALIASES.get(key, key)
    return key if key in PADS else None


# After the first CountdownBegin, a linear fade starts at +COUNTDOWN_HIDE_AT_S and ends (window hidden) at
# +COUNTDOWN_HIDE_AT_S + COUNTDOWN_FADE_S; the host runs the fade (debriefwin, op "lobby" with "fade_ms")
COUNTDOWN_HIDE_AT_S = 1.5
COUNTDOWN_FADE_S = 0.25
COUNTDOWN_LAG_MAX_S = 1.0  # The watch's receive time is the anchor when it is at most this old, else the view's own clock

SHOWN_LINE = "lobby: shown ({why})"
HIDDEN_LINE = "lobby: hidden ({why})"
OFF_LINE = "lobby: off (setting); match {guid} not shown"


def _guid(value) -> str:
    return str(value or "").replace("-", "").upper()


def player_key(primary_id) -> str:
    """Delegate to live.primary_to_player_id so both modules share one player-id parser."""
    from backpost import live
    return live.primary_to_player_id(primary_id)


def is_bot(primary_id) -> bool:
    """A bot has no platform account: PrimaryId "Unknown|0|0" (or an empty or zero id). Unverified on live data:
    no bot appeared in recorded ranked matches."""
    parts = str(primary_id or "").split("|")
    return len(parts) < 2 or parts[0].strip().lower() in ("", "unknown", "none") or parts[1].strip() in ("", "0")


def _team(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value in (0, 1) else None


class LobbyWatch:
    """Live-client thread: the lobby's three moments of a ranked match, from the Stats API events.

    "match" once per MatchGuid, when a ranked match (playlist 10, 11 or 13) has its full roster with the owner in it,
    or at the countdown with at least two players; `auto` is False when the match already ran (kickoff seen, or a game
    clock under 5:00: a rejoin) or when the "match" is first sent at the countdown (MatchInitialized and
    CountdownBegin arrive in the same few ms; 1.75 s on screen is no use), so the lobby waits for the chord.
    "countdown" (with `at`: the event's now_s) at the first CountdownBegin after a "match", before the first
    kickoff; the countdowns after a goal send nothing. "kickoff" at the first RoundStarted after a "match".
    "end" at the match's first end event, the owner's PlayerLeft, a new MatchGuid or Rocket League's close. Bot
    matches and other playlists send nothing."""

    def __init__(self, owner_ids, emit, db_path=None):
        self.owner_ids = {str(x) for x in owner_ids}
        self.emit = emit
        self.db_path = None if db_path is None else str(db_path)
        self._reset(None)

    def _reset(self, guid) -> None:
        self.guid = guid
        self.playlist: int | None = None
        self.roster: dict[str, dict] = {}  # PrimaryId -> {"id", "name", "team"}; a leaver stays in it
        self.sent = False
        self.kicked = False
        self.counted = False  # The first CountdownBegin was seen
        self.late = False
        self.ended = False
        self.bot = False

    def feed(self, name, data, now_s=None) -> None:
        data = data if isinstance(data, dict) else {}
        if name == "PlayerLeft" and self.guid and self.sent and self._is_owner(data.get("PrimaryId")):
            self._end("owner left")  # The owner's PlayerLeft may carry an empty MatchGuid
            return
        guid = _guid(data.get("MatchGuid"))
        if not guid:
            return
        if name in END_EVENTS:
            if guid == self.guid:
                self._end(name)
            return
        if guid != self.guid:
            if self.guid is not None:
                self._end("new match")
            self._reset(guid)
        if self.ended:
            return
        if name == "UpdateState":
            self._update(data)
        elif name in ("MatchInitialized", "CountdownBegin") and not self.kicked:
            self._send(force=True)
            if name == "CountdownBegin" and not self.counted:
                self.counted = True
                if self.sent:
                    self.emit(("lobby", {"event": "countdown", "guid": self.guid, "at": now_s}))
        elif name == "RoundStarted" and not self.kicked:
            self.kicked = True
            if self.sent:
                self.emit(("lobby", {"event": "kickoff", "guid": self.guid}))

    def rl_closed(self) -> None:
        """Rocket League closed on the match: it ends, and is forgotten, so a rejoin of the same match in the next
        run sends its "match" again."""
        self._end("Rocket League closed")
        self._reset(None)

    def _is_owner(self, primary_id) -> bool:
        return player_key(primary_id) in self.owner_ids

    def _update(self, data: dict) -> None:
        game = data.get("Game") if isinstance(data.get("Game"), dict) else {}
        playlist = game.get("PlaylistId")
        if isinstance(playlist, int) and not isinstance(playlist, bool):
            self.playlist = playlist
        for p in data.get("Players") or []:
            if not isinstance(p, dict) or not isinstance(p.get("PrimaryId"), str) or _team(p.get("TeamNum")) is None:
                continue
            if is_bot(p["PrimaryId"]):
                self.bot = True
            self.roster[p["PrimaryId"]] = {"id": p["PrimaryId"], "name": str(p.get("Name") or ""),
                                           "team": p["TeamNum"]}
        if not self.sent and not self.kicked:
            clock = game.get("TimeSeconds")
            if game.get("bOvertime") is True or (isinstance(clock, (int, float)) and not isinstance(clock, bool)
                                                 and clock < REGULATION_S):
                self.late = True
        self._send()

    def _send(self, force: bool = False) -> None:
        if self.sent or self.bot or self.playlist not in TEAM_SIZE:
            return
        players = list(self.roster.values())
        owner = next((p for p in players if self._is_owner(p["id"])), None)
        if owner is None:
            return
        size = TEAM_SIZE[self.playlist]
        full = all(sum(p["team"] == team for p in players) >= size for team in (0, 1))
        if not full and not (force and len(players) >= 2):
            return
        self.sent = True
        self.emit(("lobby", {
            "event": "match", "guid": self.guid, "playlist": self.playlist, "owner_team": owner["team"],
            "players": [{**p, "owner": self._is_owner(p["id"])} for p in players],
            "auto": not self.kicked and not self.late and not force, "db_path": self.db_path, "owner_ids": sorted(self.owner_ids)}))

    def _end(self, why: str) -> None:
        if self.sent and not self.ended:
            self.emit(("lobby", {"event": "end", "guid": self.guid, "why": why}))
        self.ended = True


# ---------- the numbers (owner history, read-only) ----------


def _epoch(value) -> float | None:
    from backpost import timeutil
    when = timeutil.parse_stored(value)
    return when.timestamp() if when is not None else None


def ago(then: float | None, now: float) -> str:
    """When the owner last met a player, in words: "Today", "Yesterday", "3 days ago", "Last week", "5 weeks ago"."""
    if then is None:
        return ""
    local_then = datetime.fromtimestamp(then, timezone.utc).astimezone().date()
    local_now = datetime.fromtimestamp(now, timezone.utc).astimezone().date()
    days = (local_now - local_then).days
    if days <= 0:
        return "Today"
    if days == 1:
        return "Yesterday"
    if days < 7:
        return f"{days} days ago"
    if days < 14:
        return "Last week"
    if days < 60:
        return f"{days // 7} weeks ago"
    return f"{days // 30} months ago"


def _rosters_for(con: sqlite3.Connection, guids: set[str]) -> dict[str, dict[str, int]]:
    ordered = sorted(guids)
    if not ordered:
        return {}
    ends: dict[str, int] = {}
    for i in range(0, len(ordered), 400):
        chunk = ordered[i:i + 400]
        marks = ",".join("?" * len(chunk))
        for mg, rid in con.execute(
                f"SELECT match_guid, MIN(rowid) FROM live_events WHERE match_guid IN ({marks}) "
                "AND event IN ('MatchEnded', 'PodiumStart', 'MatchDestroyed') GROUP BY match_guid", chunk):
            key = _guid(mg)
            if key not in ends or rid < ends[key]:
                ends[key] = rid
    last_u: dict[str, int] = {}
    for i in range(0, len(ordered), 400):
        chunk = ordered[i:i + 400]
        marks = ",".join("?" * len(chunk))
        for mg, rid in con.execute(
                f"SELECT match_guid, rowid FROM live_events WHERE match_guid IN ({marks}) "
                "AND event = 'UpdateState'", chunk):
            key = _guid(mg)
            bound = ends.get(key)
            if (bound is None or rid < bound) and rid > last_u.get(key, -1):
                last_u[key] = rid
    rids = list(last_u.values())
    rosters: dict[str, dict[str, int]] = {}
    for i in range(0, len(rids), 400):
        chunk = rids[i:i + 400]
        marks = ",".join("?" * len(chunk))
        for match_guid, primary_id, team in con.execute(
                "SELECT e.match_guid, json_extract(p.value, '$.PrimaryId'), json_extract(p.value, '$.TeamNum') "
                f"FROM live_events e, json_each(e.data, '$.Players') p WHERE e.rowid IN ({marks})", chunk):
            key = _guid(match_guid)
            if isinstance(primary_id, str) and _team(team) is not None:
                rosters.setdefault(key, {})[player_key(primary_id)] = team
    return rosters


def _rosters(con: sqlite3.Connection, guids: set[str]) -> dict[str, dict[str, int]]:
    """{normalised match_guid: {player_key: team}} for `guids`, using the covering index live_events_key
    (match_guid, event, received_at) and PK rowid lookups instead of scanning all of live_events. Falls back to
    normalising stored live_events GUIDs only for matches not found by the exact forms."""
    if not guids:
        return {}
    rosters = _rosters_for(con, guids)
    wanted = {_guid(g) for g in guids} - {""}
    missing = wanted - set(rosters)
    if missing:
        extra = {mg for (mg,) in con.execute(
            "SELECT DISTINCT match_guid FROM live_events WHERE match_guid IS NOT NULL AND match_guid != ''")
            if _guid(mg) in missing and mg not in guids}
        if extra:
            all_missing = extra | {g for g in guids if _guid(g) in missing}
            for key, roster in _rosters_for(con, all_missing).items():
                if key in missing:
                    rosters[key] = roster
    return rosters


# {database path: {normalised match_guid: roster}}: the rosters already read, for the engine's life. The stored events of
# a match do not change once it is over, so each ranked start reads only the matches since the last one. A match counts
# as over SETTLED_S after its end: its last events can still be on their way to the database before that.
_HELD_ROSTERS: dict[str, dict[str, dict[str, int]]] = {}
SETTLED_S = 3600.0


def _history_rosters(con: sqlite3.Connection, db_path, ledger: dict, raw_guids: set[str],
                     now: float) -> dict[str, dict[str, int]]:
    """The rosters of the `ledger` matches ({normalised match_guid: (ended, won)}); {} for a match with no events, held
    too, as each look for its events reads the whole index."""
    held = _HELD_ROSTERS.setdefault(str(db_path), {})
    read = _rosters(con, {g for g in raw_guids if _guid(g) not in held})
    for key, (ended, _won) in ledger.items():
        if key not in held and (ended is None or now - ended > SETTLED_S):
            held[key] = read.get(key) or {}
    return {key: held[key] if key in held else read.get(key) or {} for key in ledger}


def _session_start(con: sqlite3.Connection) -> float | None:
    """The start (epoch) of the owner's session that holds the open Rocket League run (the rl_sessions row without
    an end, the newest when there are several), None when no run is open. Reads focus.session_windows so the lobby
    shares the one-run session rule with Home, Session, Matches and the match page; an open run whose start cannot
    be read gives None."""
    from backpost import focus
    run = con.execute(
        "SELECT id, started_at FROM rl_sessions WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1").fetchone()
    if not run:
        return None
    run_id, started_at = run
    for window in focus.session_windows(con):
        if run_id in window["member_ids"]:
            started_at = window["started_at"]
            break
    return _epoch(started_at)


def numbers(db_path, owner_ids, players, guid=None, now: float | None = None,
            records: str = DEFAULT_RECORDS) -> dict:
    """The owner's history with this lobby, from backpost.db opened read-only:
    {"players": {PrimaryId: None | {"with": {games, wins, losses}, "against": {...}, "last": "2 days ago"}},
     "session": None | {"wins", "losses"}}. Only ledger matches that ended in a win or a loss count (an abandoned
    match does not); the match `guid` itself never counts. With and Vs count ranked matches only (RANKED_PLAYLISTS),
    scoped by `records` ("all_time", "session" for the session of the open run, or "hidden" to skip history reads).
    `session` is the owner's record of the session that holds the open Rocket League run (_session_start: the open
    run, as on the other pages) across all playlists, None when no run is open. Raises on a database fault (the
    caller shows it)."""
    scope = normalize_records(records)
    now = time.time() if now is None else now
    owners = {str(x) for x in owner_ids}
    others = {player_key(p["id"]): p["id"] for p in players if not p.get("owner")}
    out = {pid: None for pid in others.values()}
    from backpost.backup import readonly_uri
    con = sqlite3.connect(readonly_uri(db_path), uri=True, timeout=2.0)  # A # ? or % in the path stays path
    try:
        session = None
        start = _session_start(con)
        cur_guid = _guid(guid)
        session_ledger: dict[str, bool] = {}
        ledger: dict[str, tuple[float | None, bool]] = {}
        raw_guids: set[str] = set()
        need_history = scope == "all_time" or (scope == "session" and start is not None)
        if need_history:
            for match_guid, ended_at, outcome, is_ranked in con.execute(
                    "SELECT match_guid, ended_at, outcome, "
                    f"(typeof(playlist) = 'integer' AND playlist IN ({_RANKED_SQL})) "
                    "FROM matches WHERE outcome IN ('win', 'loss')"):
                key = _guid(match_guid)
                if not key or key == cur_guid:
                    continue
                ended = _epoch(ended_at)
                won = outcome == "win"
                if start is not None and ended is not None and ended >= start:
                    session_ledger[key] = won
                if not is_ranked:
                    continue
                if scope == "session" and (ended is None or ended < start):
                    continue
                ledger[key] = (ended, won)
                raw_guids.add(key)
                if match_guid:
                    raw_guids.add(str(match_guid))
        elif start is not None:
            for match_guid, ended_at, outcome in con.execute(
                    "SELECT match_guid, ended_at, outcome FROM matches WHERE outcome IN ('win', 'loss')"):
                key = _guid(match_guid)
                if not key or key == cur_guid:
                    continue
                ended = _epoch(ended_at)
                if ended is not None and ended >= start:
                    session_ledger[key] = outcome == "win"
        for key, roster in _history_rosters(con, db_path, ledger, raw_guids, now).items():
            own_team = next((team for pid, team in roster.items() if pid in owners), None)
            if own_team is None:
                continue
            ended, won = ledger[key]
            for pid, team in roster.items():
                if pid not in others:
                    continue
                row = out[others[pid]]
                if row is None:
                    row = out[others[pid]] = {"with": {"games": 0, "wins": 0, "losses": 0},
                                              "against": {"games": 0, "wins": 0, "losses": 0}, "at": None}
                side = row["with" if team == own_team else "against"]
                side["games"] += 1
                side["wins" if won else "losses"] += 1
                if ended is not None and (row["at"] is None or ended > row["at"]):
                    row["at"] = ended
        for pid, row in out.items():
            if row is not None:
                row["last"] = ago(row.pop("at"), now)
        if start is not None:
            results = list(session_ledger.values())
            session = {"wins": sum(results), "losses": len(results) - sum(results)}
        return {"players": out, "session": session}
    finally:
        con.close()


# ---------- what shows (overlay thread) ----------

def _call_numbers(fn, db_path, owner_ids, players, guid, scope):
    """Call `numbers_fn`, forwarding `records` when it accepts it (keeps fixed-arg stubs working)."""
    args = (db_path, owner_ids, players, guid)
    params = inspect.signature(fn).parameters
    if "records" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, records=scope)
    pos = [p for p in params.values()
           if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    if len(pos) >= 6 or any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params.values()):
        return fn(*args, None, scope)
    return fn(*args)


class LobbyView:
    """Overlay thread: the lobby's state and its host ops. `sink` sends one op to the overlay host; `settings` reads
    {"on", "hide_at_kickoff", "pad"} (config.yaml, fresh); `post` puts a message on the overlay queue (the numbers come
    back that way); `runner` starts the numbers read off the overlay thread; `clock` is the countdown fade's clock
    (time.monotonic, as the live client's now_s and the overlay tick); `game_front` says if Rocket League is in front
    at the call, with no delay: the lobby opens by itself only then."""

    def __init__(self, sink, settings=None, post=None, runner=None, numbers_fn=None, clock=time.monotonic,
                 game_front=lambda: True, session_mmr=None):
        self.sink = sink
        self.settings = settings or (lambda: dict(DEFAULT_SETTINGS))
        self.post = post or (lambda msg: None)
        self.runner = runner or (lambda fn: threading.Thread(target=fn, name="backpost-lobby", daemon=True).start())
        self.numbers_fn = numbers_fn or numbers
        self.clock = clock
        self.game_front = game_front
        self.session_mmr = session_mmr or (lambda _playlist: None)
        # The lobby chord the engine holds, as key names (["Ctrl", "Shift", "L"]); the overlay sets them at each
        # register pass and rebind (overlay._queue_chords); [] while none is held. The card's foot line names them.
        self.keys: list[str] = []
        # The last input device ("controller" or "keyboard"), set by the overlay (overlay._device_changed); the
        # payload carries it so the foot line names one option
        self.device = "keyboard"
        self.guid = None
        self.countdown_at: float | None = None  # The first CountdownBegin (clock time) while its fade is due
        self.counted = False  # This match's countdown was seen
        self.match: dict | None = None
        self.records: str | None = None
        self.result: dict | None = None
        self.mmr_total: int | None = None
        self.failed = False
        self.shown = False
        self.kicked = False
        self.parked = False  # Shown, but its window is hidden while another app holds the front
        self.waiting = False  # The match started behind another app: not shown yet, `front` shows it on the return
        self._away_since = None

    AWAY_S = 1.5  # overlay.FOREGROUND_HIDE_S: another app must hold the front this long before the lobby hides

    @property
    def active(self) -> bool:
        """A ranked match is on: the chord and the button act (the button poll runs only then)."""
        return self.guid is not None

    def _settings(self) -> dict:
        try:
            got = self.settings()
        except Exception as exc:
            warn("lobby", exc, "settings", once="lobby-settings")
            got = None
        return {**DEFAULT_SETTINGS, **(got if isinstance(got, dict) else {})}

    def on_watch(self, info) -> None:
        if not isinstance(info, dict):
            return
        event, guid = info.get("event"), info.get("guid")
        if event == "match":
            self._hide("new match")
            settings = self._settings()
            if not settings["on"]:
                self.guid = self.match = self.records = None
                print(OFF_LINE.format(guid=str(guid)[:8]), flush=True)
                return
            records = normalize_records(settings.get("records"))
            self.guid, self.match, self.records, self.result, self.failed = guid, info, records, None, False
            self.mmr_total = self._read_session_mmr(info.get("playlist"))
            self.kicked = not info.get("auto")
            self.countdown_at, self.counted = None, False
            self.runner(lambda: self._read(info, records))
            if info.get("auto"):
                if self.game_front():
                    self._show("match start")
                else:
                    self.waiting = True
                    # A journal notice can hold the lobby's window; from the match start only the lobby closes it
                    self.sink({"op": "lobby", "open": False})
        elif event == "mmr":
            if self.guid is None or not isinstance(self.match, dict):
                return
            if info.get("playlist") != self.match.get("playlist"):
                return
            total = info.get("total")
            value = total if type(total) is int else None
            if value != self.mmr_total:
                self.mmr_total = value
                if self.shown and not self.parked:
                    self._send()
        elif guid != self.guid or self.guid is None:
            return
        elif event == "numbers":
            self.result, self.failed = info.get("numbers"), info.get("failed") is True
            if self.shown and not self.parked:  # Parked: another app is in front; `front` sends them on the return
                self._send()
        elif event == "countdown":
            if not self.kicked and not self.counted:  # A late lobby (auto False) is kicked: no fade
                self.counted = True  # One fade per match
                self.countdown_at = self._anchor(info.get("at"))
                self.countdown_step()
        elif event == "kickoff":
            self.kicked = True
            self.countdown_at = None
            if (self.shown or self.waiting) and self._settings()["hide_at_kickoff"]:
                self._hide("kickoff")  # The backstop when the countdown fade did not run
        elif event == "end":
            self.end(info.get("why") or "match end")

    def end(self, why: str) -> None:
        """The match is over for the lobby: a shown card hides, and the chord and the button do nothing."""
        self._hide(why)
        self.guid = self.match = self.records = self.result = self.mmr_total = self.countdown_at = None

    def _read_session_mmr(self, playlist) -> int | None:
        try:
            value = self.session_mmr(playlist)
        except Exception as exc:
            warn("lobby", exc, "session mmr", once="lobby-session-mmr")
            return None
        return value if type(value) is int else None

    def _anchor(self, at) -> float:
        """The countdown's start on the view's clock: the watch's receive time when it is recent (both are
        time.monotonic in the engine), else now."""
        now = self.clock()
        if isinstance(at, (int, float)) and not isinstance(at, bool) and 0 <= now - at <= COUNTDOWN_LAG_MAX_S:
            return float(at)
        return now

    def countdown_step(self) -> None:
        """On each overlay tick (front) and at the countdown: once COUNTDOWN_HIDE_AT_S have passed since the
        first CountdownBegin, the shown lobby fades out (hide_at_kickoff setting on). The fade ends at +1.75 s
        however late the tick is: a late tick sends a shorter fade, one past the end a plain hide. One shot."""
        if self.countdown_at is None:
            return
        left = self.countdown_at + COUNTDOWN_HIDE_AT_S + COUNTDOWN_FADE_S - self.clock()
        if left > COUNTDOWN_FADE_S:
            return
        self.countdown_at = None
        if (self.shown or self.waiting) and self._settings()["hide_at_kickoff"]:
            self._hide("countdown", fade_ms=int(round(max(0.0, left) * 1000)))

    def _read(self, info: dict, records: str | None = None) -> None:
        """Worker thread: the numbers, posted back to the overlay queue; a fault is logged and shown as one line."""
        scope = normalize_records(records if records is not None else self._settings().get("records"))
        try:
            result = _call_numbers(self.numbers_fn, info.get("db_path"), info.get("owner_ids") or (),
                                   info.get("players") or (), info.get("guid"), scope)
            self.post(("lobby", {"event": "numbers", "guid": info.get("guid"), "numbers": result}))
        except Exception as exc:
            warn("lobby", exc, "history read")
            self.post(("lobby", {"event": "numbers", "guid": info.get("guid"), "numbers": None, "failed": True}))

    def front(self, rl_front: bool, now: float) -> None:
        """Overlay tick: the lobby's window hides while another app holds the front (AWAY_S on consecutive ticks)
        and comes back with Rocket League; its shown state does not change. A lobby whose match started behind another
        app (`waiting`) shows here first, when Rocket League is back in front. The tick also runs the countdown
        fade (countdown_step, on the view's own clock)."""
        self.countdown_step()
        if rl_front:
            self._away_since = None
            if self.waiting and self.game_front():  # `rl_front` stays true for a while after a switch
                self._show("back in Rocket League")
            if self.parked:
                self.parked = False
                if self.shown:
                    self._send()
            return
        if not self.shown or self.parked:
            return
        if self._away_since is None:
            self._away_since = now
        if now - self._away_since >= self.AWAY_S:
            self.parked = True
            self.sink({"op": "lobby", "open": False})

    def toggle(self, source: str = "chord") -> None:
        if not self.active:
            return
        if self.shown:
            self._hide(source)
        else:
            self._show(source)

    def device_changed(self, device) -> None:
        """A new last input device. A shown lobby (not parked) gets one open op with the fresh payload, the path the
        numbers re-send takes; a hidden or parked lobby only keeps the value for its next show."""
        device = "controller" if device == "controller" else "keyboard"
        if device == self.device:
            return
        self.device = device
        if self.shown and not self.parked:
            self._send()

    def _show(self, why: str) -> None:
        self.waiting = False
        if self._send() is False:  # The sink could not deliver it (no overlay host): still hidden
            return
        self.shown, self.parked, self._away_since = True, False, None
        print(SHOWN_LINE.format(why=why), flush=True)

    def _hide(self, why: str, fade_ms: int = 0) -> None:
        self.waiting = False
        if not self.shown:
            return
        self.shown = self.parked = False
        print(HIDDEN_LINE.format(why=why), flush=True)
        op = {"op": "lobby", "open": False}
        if fade_ms > 0:
            op["fade_ms"] = fade_ms  # The host fades the window to alpha 0 over this time, then hides it
        self.sink(op)

    def _send(self):
        return self.sink({"op": "lobby", "open": True, "data": self.payload()})

    def payload(self) -> dict:
        """What the page draws: the game label, both teams (blue first) with each player's numbers, the owner's
        session record and the state ("loading" until the numbers come, "ready", "failed"). The keys that hide
        it, as the pill gets the sheet's: `keys`, the chord the engine holds (key names, [] for none), and `pad`, the
        lobby's controller button as one keycap (PAD_CAPS, "" for Off), read fresh from config.yaml, so a change in
        Settings shows in the next payload. `device`, the last input device, so the line names one of the two."""
        match = self.match or {}
        result = self.result if isinstance(self.result, dict) else {}
        met = result.get("players") if isinstance(result.get("players"), dict) else {}
        state = "failed" if self.failed else "ready" if self.result is not None else "loading"
        settings = self._settings()
        records = self.records if self.records is not None else normalize_records(settings.get("records"))
        teams = []
        for team in (0, 1):
            rows = []
            for p in match.get("players") or []:
                if p.get("team") != team:
                    continue
                row = {"name": p.get("name") or "", "owner": bool(p.get("owner"))}
                if not row["owner"] and state == "ready" and records != "hidden":
                    row["met"] = met.get(p.get("id"))
                rows.append(row)
            rows.sort(key=lambda r: (not r["owner"], r["name"].lower()))
            teams.append({"team": team, "players": rows})
        playlist = match.get("playlist")
        out = {"match_guid": self.guid, "label": playlist_label(playlist), "mode": PLAYLIST_MODES.get(playlist),
               "owner_team": match.get("owner_team"), "state": state, "records": records, "teams": teams,
               "session": result.get("session") if state == "ready" else None,
               "keys": [str(key) for key in self.keys], "pad": PAD_CAPS.get(settings["pad"], ""),
               "device": "controller" if getattr(self, "device", None) == "controller" else "keyboard"}
        if self.mmr_total is not None:
            out["session_mmr"] = self.mmr_total
        return out


# ---------- the controller button (XInput) ----------

class _XINPUT_GAMEPAD(ctypes.Structure):
    _fields_ = [("wButtons", ctypes.c_ushort), ("bLeftTrigger", ctypes.c_ubyte), ("bRightTrigger", ctypes.c_ubyte),
                ("sThumbLX", ctypes.c_short), ("sThumbLY", ctypes.c_short), ("sThumbRX", ctypes.c_short),
                ("sThumbRY", ctypes.c_short)]


class _XINPUT_STATE(ctypes.Structure):
    _fields_ = [("dwPacketNumber", ctypes.c_ulong), ("Gamepad", _XINPUT_GAMEPAD)]


def _xinput():
    """XInputGetState from xinput1_4 (Windows 8 and later), else xinput9_1_0; None when neither loads."""
    if sys.platform != "win32":
        return None
    for name in ("xinput1_4", "xinput9_1_0"):
        try:
            fn = ctypes.WinDLL(name).XInputGetState
        except (OSError, AttributeError):  # silent: try the next library
            continue
        fn.argtypes = [ctypes.c_ulong, ctypes.POINTER(_XINPUT_STATE)]
        fn.restype = ctypes.c_ulong
        return fn
    return None


class PadPoll:
    """A controller button: XInputGetState on the four pads every POLL_S while `wanted()` is true (the lobby: a ranked
    match is on; the sheet: a report to show); one `press()` per press of the set button (a rising edge on any
    pad). An empty slot is tried again only every EMPTY_S (XInput is slow on empty slots). Reads only: nothing is sent
    to the pad or the game. `name` names the log lines and the thread ("lobby", "sheet")."""
    POLL_S = 0.05
    EMPTY_S = 2.0
    IDLE_S = 0.5

    def __init__(self, wanted, button, press, get_state=None, name="lobby"):
        self.name = name
        self.wanted = wanted  # callable() -> bool
        self.button = button  # callable() -> the XInput mask of the set button (0: off)
        self.press = press
        self.get_state = get_state if get_state is not None else _xinput()
        self.stop = threading.Event()
        self._down = [False] * 4
        self._empty_until = [0.0] * 4
        self._armed = False  # The first read after an idle spell only notes which pads hold the button

    def start(self) -> "PadPoll | None":
        if self.get_state is None:
            print(f"{self.name}: no XInput; the controller button is off", flush=True)
            return None
        threading.Thread(target=self._run, name=f"backpost-{self.name}-pad", daemon=True).start()
        return self

    def step(self, now: float, mask: int | None = None, arm: bool = False) -> None:
        """One read of the four pads; a press of the set button calls press() once. `mask`: the button the loop
        already read (one settings read per poll); None reads it. `arm`: note the button's state, no press."""
        mask = self.button() if mask is None else mask
        state = _XINPUT_STATE()
        for slot in range(4):
            if now < self._empty_until[slot]:
                continue
            if self.get_state(slot, ctypes.byref(state)) != 0:  # ERROR_DEVICE_NOT_CONNECTED or another error
                self._empty_until[slot] = now + self.EMPTY_S
                self._down[slot] = False
                continue
            down = bool(mask) and bool(state.Gamepad.wButtons & mask)
            if down and not self._down[slot] and not arm:
                self.press()
            self._down[slot] = down

    def poll(self, now: float) -> bool:
        """One turn of the loop: True when the pads were read (wanted and a button set). The first read after an
        idle spell arms the poll, so a button already held when the poll starts is not a press (View held for the
        scoreboard as the match ends must not open the sheet); the next press after its release is."""
        mask = self.button() if self.wanted() else 0
        if not mask:
            self._down, self._armed = [False] * 4, False
            return False
        self.step(now, mask, arm=not self._armed)
        self._armed = True
        return True

    def _run(self) -> None:
        while not self.stop.is_set():
            try:
                if self.poll(time.monotonic()):
                    self.stop.wait(self.POLL_S)
                    continue
            except Exception as exc:
                warn(self.name, exc, "controller read", once=f"{self.name}-pad")
            self.stop.wait(self.IDLE_S)

    @staticmethod
    def capture(timeout_s: float = CAPTURE_TIMEOUT_S, get_state=None, clock=time.monotonic,
                sleep=None, stop=None) -> str | None:
        """Wait up to `timeout_s` (default 10 s) for the next digital XInput button press; None on timeout."""
        return capture_pad(timeout_s=timeout_s, get_state=get_state, clock=clock, sleep=sleep, stop=stop)


def capture_pad(timeout_s: float = CAPTURE_TIMEOUT_S, get_state=None, clock=time.monotonic,
                sleep=None, stop=None) -> str | None:
    """Return the name of the next digital XInput button pressed (rising edge on any of the four pads),
    or None if no button is pressed within `timeout_s` (default 10 s), `stop` is set, or XInput is unavailable."""
    reader = get_state if get_state is not None else _xinput()
    if reader is None:
        return None
    buttons_by_mask = [(mask, name) for name, (mask, _) in PADS.items() if mask]
    state = _XINPUT_STATE()
    prev = [0, 0, 0, 0]
    for slot in range(4):
        if reader(slot, ctypes.byref(state)) == 0:
            prev[slot] = int(state.Gamepad.wButtons)
    deadline = clock() + max(0.0, float(timeout_s))
    wait = sleep if sleep is not None else (stop.wait if stop is not None else time.sleep)
    while True:
        if stop is not None and stop.is_set():
            return None
        for slot in range(4):
            if reader(slot, ctypes.byref(state)) != 0:
                prev[slot] = 0
                continue
            now_bits = int(state.Gamepad.wButtons)
            fresh = now_bits & ~prev[slot]
            prev[slot] = now_bits
            if fresh:
                for mask, name in buttons_by_mask:
                    if fresh & mask:
                        return name
        remaining = deadline - clock()
        if remaining <= 0:
            return None
        wait(min(PadPoll.POLL_S, remaining))
