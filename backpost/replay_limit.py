"""The red notices before a replay is lost: one match left, the limit reached, and Rocket League opened before the
replays of its last close are here (red_notice.RedNotice shows them).

PsyNet lists the last HISTORY_SIZE matches of an account, and Backpost downloads with the game closed only. While the
oldest waiting replay is on the place before the last (replay_count), one more match fits. On the last place the next
match removes it.

**When.** After a match that brought the count to one of the two places (_reached), and when Rocket League opens
(_at_open, the one rule for a start): with the count there already, or with any replay that waits because the start cut
the last close off. The notice stands in the end screen and the menus until the next match starts. While it stands the
count is read again every REFRESH_S: a replay that the player saves in the game changes the words or takes the notice
away. While the fetch of the last close still runs the count is read every DOWNLOAD_S, with a notice or without one: how
that fetch ends decides what stands.

**Threads.** One count can read many replay headers, so each read has a thread of its own, and the overlay thread takes
the answer at a later tick. The live thread only queues the end of a match."""
from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass, replace

from backpost import brand, db, replay_count
from backpost.journal import MATCH_PHASES
from backpost.logutil import warn
from backpost.red_notice import Card
from backpost.replay_fetch import HISTORY_SIZE, game_update_stands

NOTICE_AT = HISTORY_SIZE - 1
PHASES = ("ended", "menu")
REFRESH_S = 15.0
DOWNLOAD_S = 2.0
RETRY_S = 5.0  # After a read that failed, such as a busy database
PENDING_S = 3.0  # The journal reminder waits this long for an answer
# Why the count is asked: the game opened, a match is over, or a notice stands or a download runs
OPEN, MATCH, AGAIN = "open", "match", "again"


@dataclass(frozen=True)
class Reading:
    count: replay_count.Count
    newest: str  # The match on place 1
    downloads: bool  # False: the last download ended on a game update, so a close brings nothing
    # ReplayFetcher.last_close; both False once a match was played since the start, which is the reason then
    cut_off: bool = False
    downloading: bool = False


def reader(path, cfg, last_close=None, *, wall=time.time):
    """read(over) -> Reading, or None while no count shows (replay_count.reading). Raises what the database raises.
    `last_close`: the replay fetcher's, None without one. `wall` is injectable (tests)."""
    def read(over: bool) -> Reading | None:
        # Asked before the count: of a download that ends in between, the count then has every file
        cut_off, downloading = (False, False) if over or last_close is None else last_close()
        # The game closed after its last match then. That match holds its place, also when it has no end yet and the
        # player can join it again
        over = over or cut_off or downloading
        con = db.connect_readonly(path)
        try:
            found = replay_count.reading(con, cfg, now=wall(), over=over)
        finally:
            con.close()
        if found is None:
            return None
        # The game update of an earlier fetch stands in its file until the fetch that runs now has ended
        downloads = downloading or not game_update_stands(cfg.data_dir)
        return Reading(found.count, found.newest, downloads, cut_off, downloading)
    return read


def _at_open(now: Reading) -> bool:
    """Rocket League opened: the notice is due when the count is on one of the two places, or when the start cut the last
    close off and any replay waits. A notice that stands goes by the same rule."""
    return now.count.waiting >= NOTICE_AT or (now.count.waiting > 0 and now.cut_off and not now.downloading)


def _reached(before: Reading | None, now: Reading) -> bool:
    """A match came to place 1: the notice is due when it brought the count to one of the two places. Past the limit
    each match loses one more replay, and no new notice comes."""
    if now.count.waiting < HISTORY_SIZE:
        return now.count.waiting == NOTICE_AT
    if before is None:
        return not now.count.lost
    return before.count.waiting < HISTORY_SIZE or now.count.lost == before.count.lost


def words(now: Reading) -> Card:
    """The card of a reading with a notice due."""
    waiting, sure = now.count.waiting, now.count.sure
    if waiting >= HISTORY_SIZE and now.downloads and now.downloading:
        kind, title = "still-downloading", brand.LIMIT_DOWNLOADING
        line, hint = brand.LIMIT_DOWNLOADING_LINE, brand.LIMIT_DOWNLOADING_HINT
    elif waiting >= HISTORY_SIZE and now.downloads and now.cut_off:
        kind, title = "opened-too-soon", brand.LIMIT_TOO_SOON
        line, hint = brand.LIMIT_TOO_SOON_LINE, brand.LIMIT_TOO_SOON_HINT
    elif waiting >= HISTORY_SIZE:
        kind, title = "limit-reached", brand.LIMIT_REACHED
        line, hint = brand.LIMIT_REACHED_LINE, brand.LIMIT_REACHED_HINT
    elif waiting < NOTICE_AT:
        kind, title = "games-left", brand.LIMIT_GAMES_LEFT if sure else brand.LIMIT_GAMES_AT_MOST
        line, hint = brand.LIMIT_GAMES_LEFT_LINE if waiting > 1 else brand.LIMIT_LAST_REPLAY_LINE, brand.LIMIT_HINT
    elif sure:
        kind, title, line, hint = "one-left", brand.LIMIT_ONE_LEFT, brand.LIMIT_ONE_LEFT_LINE, brand.LIMIT_HINT
    else:
        kind, title, line, hint = "one-left", brand.LIMIT_AT_MOST, brand.LIMIT_AT_MOST_LINE, brand.LIMIT_HINT
    if not now.downloads:
        line, hint = brand.LIMIT_NO_DOWNLOAD_LINE, brand.LIMIT_NO_DOWNLOAD_HINT
    return Card(kind, *(text.format(size=HISTORY_SIZE, waiting=waiting, left=HISTORY_SIZE - waiting)
                        for text in (title, line, hint)))


def _thread(work) -> None:
    threading.Thread(target=work, name="backpost-replay-limit", daemon=True).start()


class ReplayLimit:
    """The rule for red_notice.RedNotice. `read(over)`: `reader`'s; `over` True: no match is on now. `start` runs one
    read (tests run it at once)."""

    def __init__(self, read, *, log=print, start=_thread):
        self._read, self._log, self._start = read, log, start
        self._ended: queue.SimpleQueue = queue.SimpleQueue()  # Matches that ended, from the live thread
        self._answers: queue.SimpleQueue = queue.SimpleQueue()  # (the ask's number, Reading or None, the read failed)
        self._last: Reading | None = None
        self._stands = False
        self._up = False
        self._opened = False  # Rocket League opened and its count was not asked yet
        self._playing = False  # A match runs, and its end did not come yet
        self._was = "unknown"
        self._why: str | None = None  # The ask that is due or under way
        self._due_at = 0.0
        self._number = 0  # An answer to an earlier ask is dropped
        self._asked_at: float | None = None  # None: no read is under way
        self._over = False
        self._match: str | None = None  # The match whose end asks (None: left with no end event)
        self._decided: tuple[str, bool] = ("", False)  # (match, its notice was due)

    def match_ended(self, state) -> None:
        """Live thread, after the match's row is stored. Every match, whatever its playlist: the count sorts them."""
        self._ended.put(replay_count.norm(getattr(state, "match_guid", "")))

    def rl_check(self, up: bool) -> None:
        if up != self._up:
            self._drop()
            self._opened, self._playing = up, False
        self._up = up

    def card(self, phase: str, now: float) -> Card | None:
        if phase in MATCH_PHASES and self._was not in MATCH_PHASES:
            self._drop()
            self._opened, self._playing = False, True
        self._was = phase
        ended = None
        while not self._ended.empty():  # Only this thread takes from the queue
            ended = self._ended.get_nowait()
        # A match that the player leaves has no end event: its row comes with the next match, and it counts now
        if ended is not None or (self._playing and phase in PHASES):
            self._playing = self._opened = False
            self._match = ended
            self._ask(MATCH, now)
        elif self._opened and phase in PHASES:
            self._opened = False
            self._match = None
            self._ask(OPEN, now)
        self._take(now)
        if self._why is not None and self._asked_at is None and now >= self._due_at:
            self._go(now)
        return words(self._last) if self._stands and self._last is not None and phase in PHASES else None

    def pending(self, now: float) -> bool:
        return self._asked_at is not None and self._why != AGAIN and now - self._asked_at < PENDING_S

    def _drop(self) -> None:
        """The next match starts, or Rocket League opened or closed: the notice goes, and an answer on its way too."""
        self._stands, self._why, self._asked_at, self._match = False, None, None, None
        self._number += 1

    def _ask(self, why: str, at: float) -> None:
        self._number += 1
        self._why, self._due_at, self._asked_at = why, at, None
        if why != AGAIN:
            self._over = why == MATCH

    def _go(self, now: float) -> None:
        number, over, self._asked_at = self._number, self._over, now

        def work() -> None:
            try:
                self._answers.put((number, self._read(over), False))
            except Exception as exc:
                warn("replays", exc, "replay limit", once="replay-limit")
                self._answers.put((number, None, True))
        self._start(work)

    def _due(self, before: Reading | None, found: Reading) -> bool:
        """Each match on place 1 gets one decision. A second answer for it (left, then torn down or joined again) keeps
        that decision."""
        if (before is not None and self._match != found.newest
                and before.newest in (found.newest, self._match)):
            return False  # A cancelled match takes no place, or gives back the one that it held at a start
        match, due = self._decided
        if match != found.newest:
            # The game closed inside this match and the start counted it already: its place alone decides
            held = before is not None and before.newest == found.newest
            due = _reached(None if held else before, found)
            self._decided = found.newest, due
        return due and found.count.waiting >= NOTICE_AT

    def _take(self, now: float) -> None:
        while not self._answers.empty():
            number, found, failed = self._answers.get_nowait()
            if number != self._number:
                continue
            why, self._why, self._asked_at = self._why, None, None
            if failed:
                self._ask(why, now + RETRY_S)
                continue
            if found is None:
                self._stands = False
                continue
            before, stood = self._last, self._stands
            if (why == AGAIN and before.downloading and found.downloading and before.count.waiting >= HISTORY_SIZE
                    and found.count.waiting):
                # "Still downloading" goes when all of them are saved, so no file that lands before that changes it
                found = replace(found, count=before.count)
            self._last = found
            self._stands = self._due(before, found) if why == MATCH else _at_open(found)
            if self._stands and not (stood and (why == AGAIN or before.newest == found.newest)):
                least = "" if found.count.sure else "at least "
                self._log(f"replays: notice, {least}{found.count.waiting} of {HISTORY_SIZE} wait")
            if self._stands or found.downloading:
                self._ask(AGAIN, now + (DOWNLOAD_S if found.downloading else REFRESH_S))
