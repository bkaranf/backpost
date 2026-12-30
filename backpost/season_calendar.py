"""Known ranked season start timestamps in UTC (standard library only).

Shared by backpost.season_reset and the standalone band pull tools so the staged pull can
check season boundaries without importing the rest of the application.
"""
from __future__ import annotations

from datetime import datetime, timezone

SEASON_CALENDAR: tuple[tuple[int, datetime], ...] = (
    (20, datetime(2025, 9, 17, 16, 0, 0, tzinfo=timezone.utc)),
    (21, datetime(2025, 12, 10, 17, 0, 0, tzinfo=timezone.utc)),
    (22, datetime(2026, 3, 11, 16, 0, 0, tzinfo=timezone.utc)),
    (23, datetime(2026, 6, 10, 16, 0, 0, tzinfo=timezone.utc)),
    (24, datetime(2026, 9, 23, 16, 0, 0, tzinfo=timezone.utc)),
    (25, datetime(2026, 12, 14, 17, 0, 0, tzinfo=timezone.utc)),
)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def season_for_time(dt: datetime | None) -> int | None:
    """Return the ranked season number for `dt` from SEASON_CALENDAR, or None before the first entry."""
    utc = _as_utc(dt)
    if utc is None:
        return None
    found: int | None = None
    for season, start in SEASON_CALENDAR:
        if start <= utc:
            found = season
        else:
            break
    return found


def season_start_for_time(dt: datetime | None) -> datetime | None:
    """Return the UTC start datetime of the ranked season containing `dt`, or None before the first entry."""
    utc = _as_utc(dt)
    if utc is None:
        return None
    found: datetime | None = None
    for _, start in SEASON_CALENDAR:
        if start <= utc:
            found = start
        else:
            break
    return found


def same_calendar_season(dt_a: datetime | None, dt_b: datetime | None) -> bool:
    """Return True when both timestamps fall in the same known ranked season of SEASON_CALENDAR."""
    sa = season_for_time(dt_a)
    if sa is None:
        return False
    return sa == season_for_time(dt_b)
