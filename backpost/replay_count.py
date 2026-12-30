"""How near the replays that wait for a download are to the end of PsyNet's match history, while Rocket League runs.

PsyNet lists the last HISTORY_SIZE matches of an account and Backpost asks for the list only with the game closed, so
in a long session the oldest replay falls off the list before it can be downloaded. The count is the place of the oldest
match with no replay here, counted from the newest match, which holds place 1.

**The places.** The last answered list (psynet_matches, the rows of the newest `last_seen`) gives each match on it a
place, private ones too. The matches played since then come before them, from the live ledger. A cancelled match takes no
place, and a private one takes a place and is never waited for. Nothing here asks the network.

**Sure or not.** The count is too low when a match was played that Backpost did not see. So it is sure only when Backpost
watched the game without a break since before the last answered list: `Watch` keeps that stretch in one meta row, inside
the database, so an older copy of the database brings an older stretch with it. Nor is it sure after a match that
Backpost saw and that got no ledger row (_no_row). A match played on another device is not seen before the next list."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from backpost import brand, db, focus, paths
from backpost.constants import NO_REPLAY_PLAYLISTS, PRIVATE_PLAYLIST
from backpost.logutil import warn
from backpost.replay_fetch import HISTORY_SIZE, LATE_S, ReplayFetcher, _match_time, game_update_stands
from backpost.replay_progress import norm

WARN_AT = 15  # The count shows from this place on
WATCH_KEY = "replay_watch"  # meta: "<since>|<until>" (epoch s), the stretch Watch saw without a break
NO_FILE_KEY = "no_replay_file:{}"  # meta per account: the matches of the last list that have no replay file
NO_FILE_S = 3600.0  # A listed match with no replay file this long after its end is not waited for
KEEP_S = 30.0  # `until` is written this often while the game runs and no match is on
RETRY_S = 5.0  # And this soon after a write that found the database locked
LOCK_WAIT_S = 0.05  # Watch runs on the fetch loop's thread, which has to see the game close in time
BREAK_S = 90.0  # No online match starts and ends in a break this short
BOOT_S = 240.0  # Nor between the game's start and this long after it, while its Stats API does not answer yet
FRESH_S = 120.0  # `until` older than this while the game runs: the engine does not watch now
LEDGER_MAX = 400  # Live matches read, newest first
HEADERS_MAX = 60  # Saved files whose header is read for one count, newest first (about 30 ms each, once per file)
_OTHER = "<other>"  # Marker for an unwritten match played by another account


@dataclass(frozen=True)
class Count:
    waiting: int  # The place of the oldest match on the list whose replay is not here; 0: every replay is here
    lost: int  # The matches without a replay that are past the last place
    sure: bool  # False: a match may be missing, so both numbers can be higher


class _Place(NamedTuple):
    guid: str
    at: float  # When it ended, or started for a match of the list (epoch s)
    waits: bool  # A replay of it is expected


# ---------------------------------------------------------------- the places

def _listed(con, account: str) -> tuple[list[_Place], float | None]:
    """(the matches of the last answered list, newest first; when it was asked for)."""
    newest = con.execute("SELECT MAX(last_seen) FROM psynet_matches WHERE LOWER(account_id) = ?",
                         (account,)).fetchone()[0]
    asked = focus.stored_local(newest)
    if asked is None:
        return [], None
    row = con.execute("SELECT value FROM meta WHERE key = ?", (NO_FILE_KEY.format(account),)).fetchone()
    no_file = set(row[0].split(",")) if row else set()
    found = []
    for key, playlist, started, no_contest in con.execute(
            "SELECT match_key, playlist, started_at, no_contest FROM psynet_matches "
            "WHERE LOWER(account_id) = ? AND last_seen = ?", (account, newest)):
        start = focus.stored_local(started)
        found.append(_Place(norm(key), start.timestamp() if start is not None else 0.0,
                            not no_contest and playlist not in NO_REPLAY_PLAYLISTS and norm(key) not in no_file))
    return sorted(found, key=lambda p: -p.at), asked.timestamp()


def _ledger(con, account: str, now: float, over: bool) -> list[tuple[str, float, int | None, str | None]]:
    """(match, end, playlist, account) of the live matches, newest first."""
    rows = [(norm(guid), when.timestamp(), playlist, player) for guid, ended, playlist, player in con.execute(
        "SELECT match_guid, ended_at, playlist, player_id FROM matches WHERE match_guid IS NOT NULL "
        "ORDER BY id DESC LIMIT ?", (LEDGER_MAX,)) if (when := focus.stored_local(ended)) is not None]
    last = _unwritten(con, account, now, over)
    if last is not None:
        rows.append(last)
    return sorted(rows, key=lambda row: -row[1])


def _match_state(con, raw_guid: str) -> tuple[int | None, frozenset[str]]:
    """(playlist, lowercase player ids) in the match's newest stored UpdateState rows, up to the first with players."""
    from backpost.live import primary_to_player_id
    playlist, players = None, set()
    for (raw,) in con.execute(
            "SELECT data FROM live_events WHERE match_guid = ? AND event = 'UpdateState' "
            "ORDER BY rowid DESC LIMIT 5", (raw_guid,)):
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):  # silent: a cut row names no playlist or players
            continue
        if not isinstance(data, dict):
            continue
        if playlist is None:
            game = data.get("Game")
            if isinstance(game, dict):
                playlist = game.get("PlaylistId")
        for player in data.get("Players") or ():
            if isinstance(player, dict) and player.get("PrimaryId"):
                players.add(primary_to_player_id(player["PrimaryId"]).lower())
        if playlist is not None and players:
            break
    return playlist, frozenset(players)


def _takes_place(playlist: int | None) -> bool:
    return playlist not in NO_REPLAY_PLAYLISTS or playlist == PRIVATE_PLAYLIST


def _unwritten(con, account: str, now: float, over: bool) -> tuple[str, float, int | None, str | None] | None:
    """The match that the live client saw last, when it has no ledger row: the engine stopped before its end, the
    player left it, or another account played it. `over`: no match is on now; else a match that may belong to
    `account` whose last event is less than BREAK_S old may still be on."""
    seen = con.execute("SELECT match_guid, received_at FROM live_events WHERE match_guid != '' "
                       "ORDER BY rowid DESC LIMIT 1").fetchone()
    if seen is None or not norm(seen[0]):
        return None
    raw_guid, at = seen[0], db._epoch(seen[1])
    guid = norm(raw_guid)
    if at is None:
        return None
    if con.execute("SELECT 1 FROM matches WHERE REPLACE(UPPER(match_guid), '-', '') = ?", (guid,)).fetchone():
        return None
    playlist, players = _match_state(con, raw_guid)
    if players and account not in players:
        # Another account (known or not in player_ids) played this match: hide `account`'s count
        return (guid, at, playlist, _OTHER) if _takes_place(playlist) else None
    if not over and now - at < BREAK_S:
        return None
    return guid, at, playlist, account if players else None


def _no_row(con, account: str, placed: frozenset[str], after: float) -> bool:
    """A match that may belong to `account` that Backpost saw after `after`, before the last one seen, has no ledger
    row and is not in `placed`. The live client stores none when no play came after the kickoff or the owner was not
    seen. PsyNet may list such a match or not, so it holds no place and the count is not sure."""
    settled = placed | {norm(guid) for (guid,) in con.execute(
        "SELECT match_guid FROM matches WHERE match_guid IS NOT NULL ORDER BY id DESC LIMIT ?", (LEDGER_MAX,))}
    row = con.execute("SELECT match_guid FROM live_events WHERE match_guid != '' "
                      "ORDER BY rowid DESC LIMIT 1").fetchone()
    while row is not None:
        # The rows of one match stand together, so the row before its first one is the end of the match before it
        row = con.execute("SELECT match_guid, received_at FROM live_events WHERE match_guid != '' AND rowid < "
                          "(SELECT MIN(rowid) FROM live_events WHERE match_guid = ?) ORDER BY rowid DESC LIMIT 1",
                          (row[0],)).fetchone()
        at = db._epoch(row[1]) if row is not None else None
        if at is None or at <= after:
            return False
        guid = norm(row[0])
        if guid not in settled:
            playlist, players = _match_state(con, row[0])
            if _takes_place(playlist) and (not players or account in players):
                return True
    return False


def _board(con, account: str, now: float, over: bool) -> tuple[list[_Place], float | None] | None:
    """(every match that holds a place, newest first; when the last list was asked for), or None when the player's last
    match was on another account."""
    listed, asked = _listed(con, account)
    ledger = _ledger(con, account, now, over)
    if ledger and ledger[0][3] and ledger[0][3].lower() != account:
        return None
    on_list = {place.guid for place in listed}
    # A match that ended before the newest listed one is settled: it is on the list, or PsyNet never lists it again
    since = float("-inf") if asked is None else min(asked - LATE_S, listed[0].at if listed else asked)
    recent = [(guid, end, playlist) for guid, end, playlist, player in ledger
              if guid not in on_list and end > since and (not player or player.lower() == account)
              and _takes_place(playlist)]
    cancelled = ReplayFetcher._cancelled(con, on_list | {guid for guid, _end, _playlist in recent})
    return ([_Place(guid, end, playlist not in NO_REPLAY_PLAYLISTS)
             for guid, end, playlist in recent if guid not in cancelled]
            + [place._replace(waits=place.waits and place.guid not in cancelled) for place in listed]), asked


# ---------------------------------------------------------------- the replays that are here

_headers: dict[tuple, str] = {}  # (path, write time, size) -> the match of the file's header ("": none, or unreadable)
_headers_lock = threading.Lock()


def _match_of(path: str, stat) -> str:
    """The match of a replay file by its header, read once per file version."""
    from backpost import replay
    key = (os.path.normcase(os.path.abspath(path)), stat.st_mtime_ns, stat.st_size)
    with _headers_lock:
        if key in _headers:
            return _headers[key]
    try:
        guid = norm(replay.load_info(path).match_guid)
    except Exception as exc:
        warn("replays", exc, "saved replay header", once="replay-count-header")
        guid = ""
    with _headers_lock:
        _headers[key] = guid
        while len(_headers) > 8 * HEADERS_MAX:
            del _headers[next(iter(_headers))]
    return guid


def _here(con, places: list[_Place], folders) -> set[str]:
    """The waiting matches of `places` whose replay is here: fetched, stored as a game, or a file in `folders`. A
    replay that the player saves in the game has a name of its own, so its header names the match."""
    known = ReplayFetcher._known(con)
    left = {place.guid: place.at for place in places if place.waits and place.guid not in known}
    here = {place.guid for place in places if place.guid in known}
    if not left:
        return here
    read = known | {norm(os.path.splitext(os.path.basename(path or ""))[0]) for (path,) in con.execute(
        "SELECT path FROM games")}
    saved = []
    for folder in folders:
        if not paths.dir_exists(folder, warn_module="replays", warn_label="replay count folder check",
                                once="replay-count-folder-check"):
            continue
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    stem, ext = os.path.splitext(entry.name)
                    if ext.lower() != ".replay":
                        continue
                    stat = entry.stat()
                    if not stat.st_size:
                        continue
                    if norm(stem) in left:
                        here.add(norm(stem))
                    elif norm(stem) not in read:
                        saved.append((stat.st_mtime, entry.path, stat))
        except FileNotFoundError:  # silent: no folder, so no replay was saved there
            continue
        except OSError as exc:
            warn("replays", exc, "replay folder scan", once="replay-count-folder")
    for guid in here:
        left.pop(guid, None)
    if left:  # A file is written after its match
        saved = sorted((s for s in saved if s[0] >= min(left.values())), reverse=True, key=lambda s: s[0])
        here |= {guid for _at, path, stat in saved[:HEADERS_MAX] if (guid := _match_of(path, stat)) in left}
    return here


# ---------------------------------------------------------------- the count

@dataclass(frozen=True)
class Seen:
    """One count with the matches behind it."""
    count: Count
    newest: str  # The match on place 1; "": no match holds a place
    waits: frozenset[str]  # The matches without a replay
    places: frozenset[str]  # Every match that holds a place


def seen(con, account: str, folders, *, now: float | None = None, over: bool = False) -> Seen | None:
    """The count of `account` ('Epic:<id>'), or None when the player's last match was on another account. `folders`:
    where replays are saved. `over`: the engine asks right after a match or after the game closed, so no match is on."""
    account, now = account.lower(), time.time() if now is None else now
    board = _board(con, account, now, over)
    if board is None:
        return None
    places, asked = board
    here = _here(con, places, folders)
    at = {n: place.guid for n, place in enumerate(places, 1) if place.waits and place.guid not in here}
    since, until = _watched(con)
    placed = frozenset(place.guid for place in places)
    sure = (asked is not None and since is not None and since + LATE_S <= asked
            and (over or now - until <= FRESH_S) and not _no_row(con, account, placed, asked - LATE_S))
    return Seen(Count(max((n for n in at if n <= HISTORY_SIZE), default=0), sum(n > HISTORY_SIZE for n in at), sure),
                places[0].guid if places else "", frozenset(at.values()), placed)


def reading(con, cfg, *, now: float | None = None, over: bool = False) -> Seen | None:
    """The count of the signed-in account, or None: replay download is not on, or the last match was on another account.
    Raises what the database raises."""
    from backpost import app_settings, epic, paths
    acct = epic.account()
    if cfg is None or not acct or app_settings.replay_download_state(acct=acct) != "on":
        return None
    account = str(acct.get("account_id") or "").strip()
    if not account:
        return None
    return seen(con, account if account.startswith("Epic:") else f"Epic:{account}",
                paths.replay_watch_dirs(cfg), now=now, over=over)


def list_full(con, cfg, *, now: float | None = None) -> bool | None:
    """With the game closed: the match on the last place of the list waits for its replay, so the next match loses it.
    None: the count could not be read. Never raises."""
    try:
        found = reading(con, cfg, now=now, over=True)
        return found is not None and found.count.waiting >= HISTORY_SIZE
    except Exception as exc:
        warn("replays", exc, "full replay list", once="replay-list-full")
        return None


def shown(con, cfg, *, matches: int, now: float | None = None) -> dict | None:
    """`session_text` of the count now. Never raises."""
    try:
        found = reading(con, cfg, now=now)
        return None if found is None else session_text(found.count, matches=matches,
                                                       downloads=not game_update_stands(cfg.data_dir))
    except Exception as exc:
        warn("replays", exc, "replay count", once="replay-count")
        return None


# ---------------------------------------------------------------- its words

def session_text(found: Count, *, matches: int, downloads: bool = True) -> dict | None:
    """{text, note} of the Session page's Playing now card, or None while there is nothing to say. A count that can be
    too low says so, except at the full 20-match limit with none lost yet (there 20 of 20 is exact); once replays are
    already lost, an unsure count says 'at least {lost}'. `downloads` False: the last download ended on a game update,
    so the note does not promise one. `matches`: the number in the page's header. It leaves out Casual matches and
    earlier sessions, so the note gives the reason when the count is higher."""
    if found.waiting < WARN_AT:
        return None
    if found.waiting >= HISTORY_SIZE:
        if found.lost:
            text = brand.REPLAYS_LOST if found.sure else brand.REPLAYS_LOST_AT_LEAST
        else:
            text = brand.REPLAYS_WAITING
        note = brand.REPLAYS_FULL_NOTE if downloads else brand.REPLAYS_FULL_NO_DOWNLOAD_NOTE
    else:
        text = brand.REPLAYS_WAITING if found.sure else brand.REPLAYS_AT_LEAST
        note = brand.REPLAYS_WAITING_NOTE if downloads else brand.REPLAYS_NO_DOWNLOAD_NOTE
    if found.waiting + found.lost > matches:
        note = f"{brand.REPLAYS_ALL_COUNT} {note}"
    return {"text": text.format(n=found.waiting, lost=found.lost, size=HISTORY_SIZE),
            "note": note.format(size=HISTORY_SIZE)}


# ---------------------------------------------------------------- the check at a close

def store_no_file(con, history, account: str, asked: float) -> None:
    """Keep which matches of the answered list still have no replay file NO_FILE_S after their end: they hold a place
    and are not waited for. A file can still come later, so every answered list writes the whole set again.
    SecondsPlayed is the match clock: the real end is a minute or more after the one computed here. `history`:
    psynet.match_history's entries."""
    key = NO_FILE_KEY.format(account.lower())
    ends = {norm(e.get("guid")): (_match_time(e.get("start")) or 0.0)
            + float((e.get("match") or {}).get("SecondsPlayed") or 0.0)
            for e in history if not e.get("replay_url")}
    without = sorted(guid for guid, end in ends.items() if guid and end + NO_FILE_S < asked)
    if without:
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, ",".join(without)))
    else:
        con.execute("DELETE FROM meta WHERE key = ?", (key,))
    con.commit()


def close_line(before: Seen, after: Seen) -> str:
    """The log line that compares the count while the game ran (`before`) with the list that PsyNet answered."""
    said, found = before.count, after.count
    gone, least = len(before.waits - after.places), "" if said.sure else "at least "
    return (f"replays: count {least}{said.waiting} of {HISTORY_SIZE}, lost {said.lost if said.sure else 'not known'}; "
            f"match history {found.waiting} of {HISTORY_SIZE}, lost {least}{gone}")


# ---------------------------------------------------------------- the watch

def _watched(con, before: float = float("inf")) -> tuple[float | None, float]:
    """(since, until) of the stretch without a break; since None: none is stored. A stored live event proves that the
    engine watched at its time, so nothing has to be written during a match. Events at or after `before` (the start of
    a new engine) are left out so its own events never close a break before it started."""
    row = con.execute("SELECT value FROM meta WHERE key = ?", (WATCH_KEY,)).fetchone()
    try:
        since, until = (float(part) for part in row[0].split("|"))
    except (TypeError, ValueError):  # silent: no stretch is stored yet, or not in this form
        return None, 0.0
    for (at,) in con.execute("SELECT received_at FROM live_events ORDER BY rowid DESC"):
        epoch = db._epoch(at)
        if epoch is not None and epoch < before:
            return since, max(until, epoch)
    return since, until


def _log_end(running: bool) -> float | None:
    """The last write to Rocket League's logs (epoch s): it writes one in every run and keeps the older ones.
    `running`: leave out Launch.log, the one of the run that is on. None: no log."""
    from backpost import launchlog
    try:
        return max((path.stat().st_mtime for path in Path(launchlog.log_dir()).glob(launchlog.LOG_GLOB)
                    if not (running and path.name.lower() == "launch.log")), default=None)
    except OSError as exc:
        warn("replays", exc, "Rocket League log times", once="replay-count-logs")
        return None


class Watch:
    """Keeps the stretch in which the engine saw every match that ended. The fetch loop calls `tick` until the first
    stretch row commits (also inside a match), then about once a second while no match is on. `rl_start()`: the start
    of the running game (epoch s) or None. `started`: when this engine started (epoch s), so a first tick inside or
    after a match compares the old stretch with that time and ignores later live events. `log_end` is injectable
    (tests)."""

    def __init__(self, rl_start, log_end=_log_end, *, started: float | None = None):
        self._rl_start, self._log_end = rl_start, log_end
        self._started = started
        self._since: float | None = None  # None: not read yet
        self._running: bool | None = None
        self._down: float | None = None  # The clock since when the game runs with no Stats API link
        self._grace = BREAK_S
        self._tried = float("-inf")  # The clock of the last write
        self._stored = True  # False: the last write failed
        self._written = False  # True once this engine committed its first stretch row

    @property
    def recorded(self) -> bool:
        """True once this engine checked the stretch and committed its first meta row."""
        return self._since is not None and self._written

    def tick(self, connection, *, running: bool, linked: bool, clock: float, wall: float) -> None:
        """`connection(timeout)` -> (con, own), as ReplayFetcher._connection. Raises what the database raises."""
        if self._since is None:
            if clock - self._tried < RETRY_S:
                return
            self._tried = clock
            self._since = self._begin(connection, running, wall)
            self._tried = float("-inf")
        elif running and self._running is False:
            self._grace = BOOT_S
        if not running or linked:
            self._down, self._grace = None, self._grace if not running else BREAK_S
        elif self._down is None:
            self._down = clock
        elif clock - self._down > self._grace:
            self._since = wall  # A match may end now and nothing here sees it
        changed, self._running = running != self._running, running
        if changed or ((running or not self._stored) and clock - self._tried >= (KEEP_S if self._stored else RETRY_S)):
            self._tried, self._stored = clock, False
            con, own = connection(LOCK_WAIT_S)
            try:
                con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                            (WATCH_KEY, f"{self._since:.0f}|{wall:.0f}"))
                con.commit()
                self._stored = self._written = True
            except sqlite3.Error:
                con.rollback()  # No transaction stays open on a shared connection
                raise
            finally:
                if own:
                    con.close()

    def _begin(self, connection, running: bool, wall: float) -> float:
        """Where the stretch starts for a new engine: the stored start, unless the game may have run unseen since the
        last engine stopped. Then it starts at the last moment the game may have run unseen."""
        at = wall if self._started is None else self._started
        con, own = connection(LOCK_WAIT_S)
        try:
            since, until = _watched(con, at)
        finally:
            if own:
                con.close()
        if since is not None and -BREAK_S <= at - until <= BREAK_S:
            return since
        unseen = None if running else self._log_end(False)
        if running:
            start = self._rl_start()
            if start is None or at - start > BOOT_S:
                return at
            self._grace = BOOT_S
            unseen = self._log_end(True)
        if unseen is None:  # No log tells: up to the start of this run, or up to now
            return start if running else at
        return since if since is not None and until <= at and unseen <= until + BREAK_S else unseen
