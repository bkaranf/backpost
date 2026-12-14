"""Match times for people: games.played_at is the replay header Date in UTC; every display converts it to local time
here. Ordering stays on the raw column. Every new stored stamp is now_iso() (UTC ISO seconds '+00:00'); every
reader parses through parse_stored, which still reads the legacy forms (naive = local) without rewriting a row."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from threading import RLock

HEADER_FORMAT = "%Y-%m-%d %H-%M-%S"
_HEADER = re.compile(r"\d{4}-\d\d-\d\d \d\d-\d\d-\d\d")


def now_iso() -> str:
    """The one clock for stored stamps: UTC, ISO seconds, 'YYYY-MM-DDTHH:MM:SS+00:00'."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_stored(text) -> datetime | None:
    """An aware datetime for any stored stamp: offset ISO as written; naive ISO ('T' or space, the
    legacy rows) as local time; the replay header form as UTC; numeric text or a number as epoch seconds; else None."""
    if text is None or isinstance(text, bool):
        return None
    try:
        return datetime.fromtimestamp(float(text), timezone.utc)  # a number or numeric text: epoch seconds
    except (TypeError, OverflowError, OSError, ValueError):  # silent: parse fallback: not epoch seconds, try text
        pass
    s = str(text).strip()
    try:
        if _HEADER.fullmatch(s):
            return datetime.strptime(s, HEADER_FORMAT).replace(tzinfo=timezone.utc)
        d = datetime.fromisoformat(s)
    except ValueError:  # silent: parse fallback: not a stamp
        return None
    return d if d.tzinfo is not None else d.astimezone()


def instant_key(text) -> float:
    """Sort key for stored stamps of mixed forms: epoch seconds of parse_stored, unreadable first."""
    when = parse_stored(text)
    return when.timestamp() if when is not None else float("-inf")


class TimestampedStdout:
    """Prefix completed stdout lines with the UTC clock of now_iso() (the console engine), buffering
    partial writes."""

    def __init__(self, stream):
        self._stream = stream
        self._pending = ""
        self._lock = RLock()

    def write(self, text: str) -> int:
        with self._lock:
            self._pending += text
            while "\n" in self._pending:
                line, self._pending = self._pending.split("\n", 1)
                self._stream.write(now_iso()[11:19] + " " + line + "\n")
        return len(text)

    def flush(self):
        with self._lock:
            return self._stream.flush()

    def __getattr__(self, name):
        return getattr(self._stream, name)


def local_played_at(text) -> datetime:
    """Local, timezone-aware datetime for a played_at value: header form 'YYYY-MM-DD HH-MM-SS' or ISO.
    A value without an offset is UTC. Raises ValueError when the text is neither form."""
    s = str(text or "").strip()
    try:
        d = datetime.strptime(s, HEADER_FORMAT)
    except ValueError:  # silent: parse fallback: ISO text
        d = datetime.fromisoformat(s)
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone()


def try_local(text) -> datetime | None:
    """local_played_at, or None when the value cannot be read."""
    try:
        return local_played_at(text)
    except (TypeError, ValueError):  # silent: parse fallback: not a stamp
        return None


# ---------- shown times and dates in the user's Windows form (win_format) ----------
# The one Python formatter of every clock time and date a page or the overlay shows; ui/src/format.ts is its twin.
# 24-hour, day first (today's forms): "15:10", "Wed 25 Nov", "Wed 25 Nov 15:10", "Thu 26 Nov 2026, 14:13".
# 12-hour, month first: "3:10 PM", "Wed, Nov 25", "Wed, Nov 25, 3:10 PM", "Thu, Nov 26, 2026, 2:13 PM".
# English words whatever the PC's language; the year only when it is not this year (but always in full_text).

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _form(form):
    from backpost import win_format
    return form if form is not None else win_format.current()


def clock_text(dt, form=None) -> str:
    """'15:10' (24 h) or '3:10 PM' (12 h): the time of `dt` as given."""
    if _form(form).hour12:
        return f"{(dt.hour % 12) or 12}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}"
    return f"{dt.hour:02d}:{dt.minute:02d}"


def span_text(start, end, form=None) -> str:
    """'15:10 to 15:23'; one time when both are the same minute's instant."""
    first = clock_text(start, form)
    return first if start == end else f"{first} to {clock_text(end, form)}"


def _day(dt, year: bool, form) -> str:
    wd, mon = WEEKDAYS[dt.weekday()], MONTHS[dt.month - 1]
    if _form(form).month_first:
        return f"{wd}, {mon} {dt.day}" + (f", {dt.year}" if year else "")
    return f"{wd} {dt.day} {mon}" + (f" {dt.year}" if year else "")


def day_text(dt, now, form=None) -> str:
    """'Wed 25 Nov' or 'Wed, Nov 25'; the year when it is not `now`'s year ('Tue 25 Nov 2025', 'Tue, Nov 25, 2025')."""
    return _day(dt, dt.year != now.year, form)


def when_text(dt, now, form=None) -> str:
    """'Wed 25 Nov 10:52' (day first, as before) or 'Wed, Nov 25, 10:52 AM' (month first)."""
    f = _form(form)
    return f"{day_text(dt, now, f)}{', ' if f.month_first else ' '}{clock_text(dt, f)}"


def day_clock_text(dt, now, form=None) -> str:
    """The day, a comma and the time: 'Wed 25 Nov, 10:52' or 'Wed, Nov 25, 10:52 AM'."""
    f = _form(form)
    return f"{day_text(dt, now, f)}, {clock_text(dt, f)}"


def full_parts(dt, form=None) -> tuple[str, str]:
    """full_text's two parts, the day with its year and the time: ('Thu 26 Nov 2026', '14:13') or
    ('Thu, Nov 26, 2026', '2:13 PM'). The match head draws them as two pieces (MatchView.tsx Head)."""
    f = _form(form)
    return _day(dt, True, f), clock_text(dt, f)


def full_text(dt, form=None) -> str:
    """With the year always: 'Thu 26 Nov 2026, 14:13' or 'Thu, Nov 26, 2026, 2:13 PM'."""
    return ", ".join(full_parts(dt, form))
