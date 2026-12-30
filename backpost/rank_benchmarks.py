"""Rank band order, MMR thresholds, PsyNet tier labels and current-rank lookups.

Every band value shown in the app comes from the stat site's computed stats (benchmarks.band_values /
own_reference and stat_list.band_baseline over site_baseline.json); this module holds the rank keys (the whole bands
BAND_ORDER and the exact steps STEP_ORDER), the own rank of a playlist (own_rank_key, known_band, current_band,
current_tier), the own rank as one match started (kickoff_rank) and the names (band_label, known_own_label, LABELS,
TIER_NAMES). The developer's ballchasing pull lives in tools/rank_pull.py and tools/medians_pull.py.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from backpost.logutil import warn

BAND_ORDER = ("bronze", "silver", "gold", "platinum", "diamond", "champion", "grand-champion", "ssl")
THRESHOLDS_FILE = Path(__file__).with_name("rank_thresholds.json")
THIN_REPLAYS = 50

_THRESHOLDS_CACHE: dict[str, tuple[tuple[int, int], dict]] = {}


def thresholds(path=THRESHOLDS_FILE) -> dict:
    """The packaged band minimum MMRs per playlist ("10", "11", "13"), with "source" and "read" date."""
    p = Path(path)
    key = str(p)
    st = p.stat()
    stamp = (st.st_mtime_ns, st.st_size)
    hit = _THRESHOLDS_CACHE.get(key)
    if hit is None or hit[0] != stamp:
        data = json.loads(p.read_text(encoding="utf-8"))
        _THRESHOLDS_CACHE[key] = (stamp, data)
    else:
        data = hit[1]
    return {k: (dict(v) if isinstance(v, dict) else v) for k, v in data.items()}


def default_band(playlist, mmr, thresholds) -> str:
    """The owner's band from an MMR alone: the band whose minimum MMR is the highest one <= mmr (an SSL reading is
    "ssl"); no MMR gives "champion"."""
    if mmr is None:
        return "champion"
    minimums = thresholds[str(playlist)]
    band = BAND_ORDER[0]
    for name in BAND_ORDER:
        if minimums.get(name) is not None and mmr >= minimums[name]:
            band = name
    return band


LABELS = {"bronze": "Bronze", "silver": "Silver", "gold": "Gold", "platinum": "Platinum", "diamond": "Diamond",
          "champion": "Champion", "grand-champion": "Grand Champion", "ssl": "SSL"}
FULL_LABELS = {**LABELS, "grand-champion": "Grand Champion"}
NO_RANK_LABEL = "Rank not read yet"
STEP_PARENTS = ("gold", "platinum", "diamond", "champion", "grand-champion")
STEP_PLAYLISTS = frozenset({11, 13})
_STEP_ROMAN = {"1": "I", "2": "II", "3": "III"}
STEPS_OF = {b: (f"{b}-1", f"{b}-2", f"{b}-3") for b in STEP_PARENTS}
STEP_ORDER = tuple(s for b in STEP_PARENTS for s in STEPS_OF[b])
ALL_BANDS = BAND_ORDER + STEP_ORDER
STEP_LABELS = {f"{b}-{n}": f"{LABELS[b]} {rom}" for b in STEP_PARENTS for n, rom in _STEP_ROMAN.items()}
FULL_STEP_LABELS = {f"{b}-{n}": f"{FULL_LABELS[b]} {rom}" for b in STEP_PARENTS for n, rom in _STEP_ROMAN.items()}
PLAYLIST_LABELS = {10: "1v1", 11: "2v2", 13: "3v3"}
# PsyNet skill tiers 1-22 by name (for example tier 13 = Diamond I, tier 22 = Supersonic Legend); 0 and unknown
# tiers have no name
_TIER_RANKS = (("Bronze", "bronze"), ("Silver", "silver"), ("Gold", "gold"), ("Platinum", "platinum"),
               ("Diamond", "diamond"), ("Champion", "champion"), ("Grand Champion", "grand-champion"))
TIER_NAMES = {3 * i + d + 1: f"{name} {div}" for i, (name, _) in enumerate(_TIER_RANKS)
              for d, div in enumerate(("I", "II", "III"))}
TIER_NAMES[22] = "Supersonic Legend"
_TIER_BANDS = {3 * i + d + 1: band for i, (_, band) in enumerate(_TIER_RANKS) for d in range(3)}
_TIER_BANDS[22] = "ssl"
_TIER_STEPS = {3 * i + d + 1: f"{band}-{d + 1}" for i, (_, band) in enumerate(_TIER_RANKS)
               if band in STEP_PARENTS for d in range(3)}


def is_valid_band(band) -> bool:
    """True for any whole band (BAND_ORDER) or exact rank step (STEP_ORDER)."""
    return isinstance(band, str) and band in ALL_BANDS


DEFAULT_TARGET_RANK = "ssl"


def normalize_target_rank(rank) -> str:
    """Whole rank key from BAND_ORDER, defaulting to SSL when missing or invalid."""
    if isinstance(rank, str) and rank in BAND_ORDER:
        return rank
    return DEFAULT_TARGET_RANK


def target_rank_info(rank=None) -> dict[str, str]:
    """Target rank key and display label ({key, label}), defaulting to SSL."""
    key = normalize_target_rank(rank)
    return {"key": key, "label": LABELS[key]}


def base_band(band: str | None) -> str | None:
    """The whole BAND_ORDER key for a whole band or exact step ('champion-1' -> 'champion'); None if unknown."""
    if not isinstance(band, str):
        return None
    if band in BAND_ORDER:
        return band
    if band in STEP_ORDER:
        return band[:-2]
    return None


def band_step(band: str | None) -> str | None:
    """Roman numeral ('I', 'II', 'III') of an exact step key, else None."""
    if isinstance(band, str) and band in STEP_ORDER:
        return _STEP_ROMAN.get(band[-1])
    return None


def band_label(band: str | None, *, full: bool = False) -> str | None:
    """Display label for a whole band or exact step ('Champion I', 'Grand Champion II')."""
    if band is None:
        return None
    if full:
        return FULL_LABELS.get(band) or FULL_STEP_LABELS.get(band, str(band))
    return LABELS.get(band) or STEP_LABELS.get(band, str(band))


def step_of_tier(tier) -> str | None:
    """Exact step key ('gold-1'..'grand-champion-3') of a PsyNet tier 7-21, None outside Gold..Grand Champion."""
    if isinstance(tier, bool) or tier is None:
        return None
    if isinstance(tier, int):
        return _TIER_STEPS.get(tier)
    if isinstance(tier, float) and tier.is_integer():
        return _TIER_STEPS.get(int(tier))
    if isinstance(tier, str):
        text = tier.strip()
        if text and (text.isdigit() or (text[0] in "+-" and text[1:].isdigit())):
            return _TIER_STEPS.get(int(text))
    return None


def band_of_tier(tier) -> str | None:
    """The BAND_ORDER entry of a PsyNet tier (16-18 champion, 19-21 grand-champion, 22 ssl), None when unknown."""
    try:
        return _TIER_BANDS.get(int(tier)) if tier is not None else None
    except (TypeError, ValueError):  # silent: parse fallback: not a tier
        return None


def reference_band(own: str) -> str:
    """The band every surface compares against is the own band. A name
    outside BAND_ORDER raises ValueError."""
    return BAND_ORDER[BAND_ORDER.index(own)]


def _signed_in_player_id() -> str | None:
    """'Epic:<hex>' of the stored Epic sign-in (no network), or None."""
    try:
        from backpost import epic
        acc = epic.account()
    except Exception as exc:
        warn("rank refresh", exc, "Epic account")
        return None
    raw = str((acc or {}).get("account_id") or "").strip()
    return (raw if raw.startswith("Epic:") else f"Epic:{raw}") if raw else None


def _own_reading(con, playlist, player_id, read):
    """`read(account)` of the readings that hold the player's rank, or None. With `player_id` ('Epic:<hex>'): that
    account's readings alone, never another account's; readings stored before they named an account count for every
    account, only while no reading of the playlist names one. Without it: the signed-in account's readings, else the
    readings of any account (read(None))."""
    from backpost import db
    account = player_id or _signed_in_player_id()
    found = read(account) if account else None
    if found is None and not (player_id and db.rank_names_account(con, playlist)):
        found = read(None)
    return found


def current_rank(con, playlist, player_id=None):
    """(value, tier, division) of the player's last reading (_own_reading), or None when that account has none."""
    from backpost import db
    return _own_reading(con, playlist, player_id, lambda account: db.last_rank(con, playlist, account_id=account))


def rank_read_at(con, playlist, player_id=None) -> str | None:
    """The stored time of the reading current_rank answers with, or None."""
    from backpost import db
    row = _own_reading(con, playlist, player_id,
                       lambda account: db._last_mmr_row(con, "entered_at", playlist, account))
    return row[0] if row else None


def known_band_from(playlist, rank) -> str | None:
    """Pure helper: whole band from a current_rank tuple (value, tier, division), or None when absent."""
    if rank is None:
        return None
    own = band_of_tier(rank[1])
    if own is None and rank[0] is not None:
        floors = thresholds()
        if str(playlist) in floors:
            own = default_band(playlist, rank[0], floors)
    return own if own in BAND_ORDER else None


def rank_key_from(playlist, rank) -> str | None:
    """Pure helper: exact step key in 2v2/3v3 Gold..Grand Champion when tier is stored, else whole band, else None."""
    if rank is None:
        return None
    if playlist in STEP_PLAYLISTS:
        step = step_of_tier(rank[1])
        if step is not None:
            return step
    return known_band_from(playlist, rank)


def known_band(con, playlist, player_id=None) -> str | None:
    """The own whole band from the last detected reading, or None when no rank reading exists (no Champion fallback)."""
    return known_band_from(playlist, current_rank(con, playlist, player_id))


def own_rank_key(con, playlist, player_id=None) -> str | None:
    """The player's exact rank key for comparison: step ('champion-1') for Gold..Grand Champion in 2v2/3v3 when a
    tier is stored, else the whole band ('bronze', 'ssl', or MMR-derived), else None with no rank reading."""
    return rank_key_from(playlist, current_rank(con, playlist, player_id))


def kickoff_rank(con, playlist, player_id, match_guid) -> dict | None:
    """The rank an account had as one match started: {band: the rank key ('diamond-3'; the whole band in 1v1), label
    ('Diamond III'), before and after (MMR), change}. It comes from Rocket League's own record of the match
    (psynet_matches). None when that record is missing, names another account or playlist, was a no contest or
    abandoned, or has no valid skills or no rank yet (placements).
    A match has one record, for the account whose match history was read last: when both of the user's accounts played
    the match, the other one has none. The start time never joins them: two matches can start close together."""
    key = kickoff_key(playlist, player_id, match_guid)
    if key is None:
        return None
    return kickoff_ranks(con, [{"playlist_id": playlist, "player_id": player_id, "match_guid": match_guid}]).get(key)


def kickoff_key(playlist, player_id, match_guid) -> tuple[str, str, int] | None:
    """Lookup key (match_key, lowercase account_id, playlist) for kickoff_ranks; None when incomplete."""
    from backpost import stats_store
    key = stats_store.match_key(match_guid)
    if playlist not in PLAYLIST_LABELS or not key or not player_id:
        return None
    return (key, str(player_id).lower(), int(playlist))


def kickoff_ranks(con, items) -> dict[tuple[str, str, int], dict]:
    """Batched kickoff_rank for an iterable of game or match dicts; returns {kickoff_key: kickoff_rank dict}."""
    from backpost import stat_list
    wanted = {k for item in items
              if (k := kickoff_key(item.get("playlist_id"), item.get("player_id"), item.get("match_guid")))}
    if not wanted:
        return {}
    keys = sorted({k[0] for k in wanted})
    out: dict[tuple[str, str, int], dict] = {}
    for i in range(0, len(keys), 400):
        chunk = keys[i:i + 400]
        marks = ",".join("?" * len(chunk))
        try:
            rows = con.execute(
                f"SELECT match_key, account_id, playlist, prev_tier, prev_mmr, mmr FROM psynet_matches "
                f"WHERE match_key IN ({marks}) AND skills_valid = 1 AND no_contest = 0 AND abandoned = 0",
                chunk,
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if not stat_list.is_missing_table(exc):
                raise
            warn("rank_benchmarks", exc, "match record read", once="kickoff-rank-table")
            return {}
        for mk, account_id, playlist, prev_tier, prev_mmr, mmr in rows:
            if not account_id or None in (prev_tier, prev_mmr, mmr) or band_of_tier(prev_tier) is None:
                continue
            k = (mk, str(account_id).lower(), int(playlist))
            if k not in wanted:
                continue
            tier, before, after = int(prev_tier), int(prev_mmr), int(mmr)
            out[k] = {"band": rank_key_from(int(playlist), (before, tier, None)), "label": TIER_NAMES[tier],
                      "before": before, "after": after, "change": after - before}
    return out


def has_rank(con, playlist, player_id=None) -> bool:
    """True when the playlist has a stored rank reading (tier or MMR)."""
    return known_band(con, playlist, player_id) is not None


def known_own_label(con, playlist, player_id=None) -> str | None:
    """The own rank's name when a reading exists ('Champion I', 'Champion'), or None with no reading."""
    tier = current_tier(con, playlist, player_id)
    if tier is not None:
        return TIER_NAMES.get(int(tier))
    return LABELS.get(known_band(con, playlist, player_id))


def current_band(con, playlist, player_id=None) -> str:
    """The own band for a playlist from the last detected reading (automatic only): the stored PsyNet
    tier's band, else the MMR thresholds (rows without a tier), else Champion. Lookup order as current_rank."""
    rank = current_rank(con, playlist, player_id)
    if rank is None:
        return "champion"
    return band_of_tier(rank[1]) or default_band(playlist, rank[0], thresholds())


def current_tier(con, playlist, player_id=None) -> int | None:
    """The stored PsyNet tier of the last reading (same lookup as current_band), None when unknown."""
    rank = current_rank(con, playlist, player_id)
    return rank[1] if rank is not None and band_of_tier(rank[1]) else None
