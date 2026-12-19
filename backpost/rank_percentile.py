"""Offline rank percentile lookup and formatting per ranked playlist.

Reads the packaged rank_distribution.json (or a caller-supplied table) and maps
(playlist, mmr) to a cumulative top share in (0, 1] using piecewise Option B
interpolation: log-linear when p_i <= 0.25, linear when p_i > 0.25.
"""
from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_LOG = logging.getLogger(__name__)

DEFAULT_TABLE_PATH = Path(__file__).with_name("rank_distribution.json")
VALID_PLAYLISTS = frozenset({"10", "11", "13"})
LOG_LINEAR_THRESHOLD = 0.25
STALE_MAX_DAYS = 165
NEXT_SEASON_WAIT_DAYS = 14
NEXT_SEASON_MIN_GAMES = 10
_SEASON_RE = re.compile(r"^[a-zA-Z]*(\d+)$")


@dataclass(frozen=True)
class TopShareResult:
    """Cumulative top-share estimate for a player's MMR in one ranked playlist."""

    share: float
    upper_bound: bool


def _normalize_playlist(playlist: Any) -> str | None:
    if isinstance(playlist, bool):
        return None
    if isinstance(playlist, int):
        key = str(playlist)
    elif isinstance(playlist, str):
        key = playlist.strip()
    else:
        return None
    return key if key in VALID_PLAYLISTS else None


def _parse_season_number(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        match = _SEASON_RE.match(value.strip())
        if match:
            return int(match.group(1))
    return None


def _parse_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError as exc:
            _LOG.warning("rank_percentile: invalid date %r: %s", value, exc)
            return None
    return None


# The table is read once per file state ((path) -> (mtime_ns, size), table or None); a missing or
# broken file logs once for that state, not on each page answer
_TABLE_CACHE: dict[str, tuple[tuple[int, int] | None, dict | None]] = {}


def load_table(path: Path | str = DEFAULT_TABLE_PATH) -> dict | None:
    """Load the shipped rank distribution JSON, logging one warning on failure. Cached by the file's mtime and size:
    a page answer does not read the disk again, and a fault logs once until the file changes."""
    file_path = Path(path)
    key = str(file_path)
    try:
        st = file_path.stat()
        stamp: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
    except OSError as exc:
        if key not in _TABLE_CACHE or _TABLE_CACHE[key][0] is not None:
            _LOG.warning("rank_percentile: cannot load table %s: %s", file_path, exc)
        _TABLE_CACHE[key] = (None, None)
        return None
    hit = _TABLE_CACHE.get(key)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    data: dict | None = None
    try:
        raw = file_path.read_text(encoding="utf-8")
        loaded = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        _LOG.warning("rank_percentile: cannot load table %s: %s", file_path, exc)
    else:
        if isinstance(loaded, dict):
            data = loaded
        else:
            _LOG.warning("rank_percentile: table %s root must be a JSON object", file_path)
    _TABLE_CACHE[key] = (stamp, data)
    return data


def _within_wait(today: date | datetime, season_start: date | datetime) -> bool:
    """True while `today` is still inside the first NEXT_SEASON_WAIT_DAYS days after `season_start`."""
    if isinstance(today, datetime) and isinstance(season_start, datetime):
        now_utc = (today.astimezone(timezone.utc) if today.tzinfo
                   else today.astimezone().astimezone(timezone.utc))
        start_utc = (season_start.astimezone(timezone.utc) if season_start.tzinfo
                     else season_start.astimezone().astimezone(timezone.utc))
        return (now_utc - start_utc) < timedelta(days=NEXT_SEASON_WAIT_DAYS)
    today_date = _parse_date(today)
    start_date = _parse_date(season_start)
    if today_date is None or start_date is None:
        return True
    return (today_date - start_date).days < NEXT_SEASON_WAIT_DAYS


def _is_stale(
    table: dict,
    *,
    today: date | datetime,
    current_season: Any,
    season_start: date | datetime | None = None,
    games_played: int | None = None,
) -> bool:
    if current_season is not None:
        cur_num = _parse_season_number(current_season)
        tbl_num = _parse_season_number(table.get("season"))
        if cur_num is None or tbl_num is None:
            return True
        if (cur_num - tbl_num) > 1:
            return True
        if cur_num == tbl_num + 1:
            if games_played is not None:
                if isinstance(games_played, bool) or not isinstance(games_played, int):
                    return True
                return games_played < NEXT_SEASON_MIN_GAMES
            if season_start is not None:
                return _within_wait(today, season_start)
        return False
    today_date = _parse_date(today)
    season_end = _parse_date(table.get("season_end"))
    if today_date is None or season_end is None:
        return True
    return (today_date - season_end).days > STALE_MAX_DAYS


def _extract_tiers(table: dict, playlist_key: str) -> list[tuple[float, float]] | None:
    playlists = table.get("playlists")
    if not isinstance(playlists, dict):
        return None
    entry = playlists.get(playlist_key)
    if not isinstance(entry, dict):
        return None
    raw_tiers = entry.get("tiers")
    if not isinstance(raw_tiers, list) or not raw_tiers:
        return None

    tiers: list[tuple[float, float]] = []
    for item in raw_tiers:
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            return None
        _, min_mmr, share = item
        if isinstance(min_mmr, bool) or isinstance(share, bool):
            return None
        if not isinstance(min_mmr, (int, float)) or not isinstance(share, (int, float)):
            return None
        m_val = float(min_mmr)
        p_val = float(share)
        if not math.isfinite(m_val) or not math.isfinite(p_val) or p_val <= 0.0 or p_val > 1.0:
            return None
        # Floors rise and shares fall from row to row; a table that breaks this order would give a false line
        if tiers and (m_val <= tiers[-1][0] or p_val >= tiers[-1][1]):
            _LOG.warning("rank_percentile: playlist %s tiers out of order at floor %s", playlist_key, m_val)
            return None
        tiers.append((m_val, p_val))
    return tiers


def top_share(
    playlist: Any,
    mmr: Any,
    *,
    today: date | datetime | str,
    current_season: int | str | None = None,
    season_start: date | datetime | None = None,
    games_played: int | None = None,
    table: dict | Path | str | None = None,
) -> TopShareResult | None:
    """Return the cumulative top share for (playlist, mmr), or None when unavailable."""
    playlist_key = _normalize_playlist(playlist)
    if playlist_key is None:
        return None
    if mmr is None or isinstance(mmr, bool) or not isinstance(mmr, (int, float)):
        return None
    mmr_val = float(mmr)
    if not math.isfinite(mmr_val) or mmr_val < 0.0:
        return None

    today_date = _parse_date(today)
    if today_date is None:
        return None
    today_check: date | datetime = today if isinstance(today, datetime) else today_date

    if table is None:
        loaded = load_table(DEFAULT_TABLE_PATH)
    elif isinstance(table, (Path, str)):
        loaded = load_table(table)
    elif isinstance(table, dict):
        loaded = table
    else:
        return None
    if loaded is None:
        return None

    if _is_stale(
        loaded,
        today=today_check,
        current_season=current_season,
        season_start=season_start,
        games_played=games_played,
    ):
        return None

    tiers = _extract_tiers(loaded, playlist_key)
    if not tiers:
        return None

    if mmr_val < tiers[0][0]:
        return TopShareResult(share=1.0, upper_bound=False)
    if mmr_val >= tiers[-1][0]:
        return TopShareResult(share=tiers[-1][1], upper_bound=True)

    for idx in range(len(tiers) - 1):
        m_i, p_i = tiers[idx]
        m_next, p_next = tiers[idx + 1]
        if m_i <= mmr_val < m_next:
            t = (mmr_val - m_i) / (m_next - m_i)
            if p_i <= LOG_LINEAR_THRESHOLD:
                share = p_i * ((p_next / p_i) ** t)
            else:
                share = p_i + t * (p_next - p_i)
            return TopShareResult(share=share, upper_bound=False)

    return None


def top_share_in_tier(
    playlist: Any,
    mmr: Any,
    tier: Any,
    *,
    today: date | datetime | str,
    current_season: int | str | None = None,
    season_start: date | datetime | None = None,
    games_played: int | None = None,
    table: dict | Path | str | None = None,
) -> TopShareResult | None:
    """top_share, kept inside the stored PsyNet tier (1 Bronze I to 22 Supersonic
    Legend, the table's tier rows in order) so the rank name and the line never disagree: the share stays between the
    tier's floor share and the next tier's. A stored Supersonic Legend reads the top floor ("Top <"). No tier, or a tier
    the table does not hold: top_share as it is."""
    got = top_share(
        playlist,
        mmr,
        today=today,
        current_season=current_season,
        season_start=season_start,
        games_played=games_played,
        table=table,
    )
    if got is None or isinstance(tier, bool) or not isinstance(tier, int):
        return got
    loaded = table if isinstance(table, dict) else load_table(DEFAULT_TABLE_PATH if table is None else table)
    key = _normalize_playlist(playlist)
    tiers = _extract_tiers(loaded, key) if loaded is not None and key is not None else None
    if not tiers or not 1 <= tier <= len(tiers):
        return got
    if tier == len(tiers):
        return TopShareResult(share=tiers[-1][1], upper_bound=True)
    high, low = tiers[tier - 1][1], tiers[tier][1]
    if got.upper_bound or got.share < low:
        return TopShareResult(share=low, upper_bound=False)
    if got.share > high:
        return TopShareResult(share=high, upper_bound=False)
    return got


def share_text(percent: float) -> str:
    """The one exception to the whole-percent rule: the digits of a "Top X%" share
    in percent: 10 or more whole ("12"), 1 to 10 one decimal ("1.4"), 0.1 to 1 two ("0.22"), under 0.1 three
    ("0.009"). A value that rounds up to the next band's floor takes that band's digits ("9.96" is "10")."""
    p = float(percent)
    for floor, digits in ((10.0, 0), (1.0, 1), (0.1, 2)):
        if round(p, digits) >= floor:
            return f"{p:.{digits}f}"
    return f"{p:.3f}"


def table_season(table: dict | Path | str | None = None) -> int | None:
    """The season number of the table ("f23" is 23), None when it cannot be read."""
    loaded = table if isinstance(table, dict) else load_table(DEFAULT_TABLE_PATH if table is None else table)
    return _parse_season_number((loaded or {}).get("season"))
