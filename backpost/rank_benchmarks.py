"""Rank band order, MMR thresholds, PsyNet tier labels and current-rank lookups.

Every band value shown in the app comes from the stat site's computed stats (benchmarks.band_values /
own_reference and stat_list.band_baseline over site_baseline.json); this module holds the band choice and
label helpers (current_band, band_above, current_tier, own_label, LABELS, TIER_NAMES). The developer's
ballchasing pull lives in tools/rank_pull.py and tools/medians_pull.py.
"""
from __future__ import annotations

import json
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
          "champion": "Champion", "grand-champion": "Grand Champ", "ssl": "SSL"}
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


def current_rank(con, playlist, player_id=None):
    """(value, tier, division) of the last reading: that game's player's own (`player_id`, 'Epic:<hex>'); with no
    rows (or no player) the signed-in account's; with neither, the latest reading of any account."""
    from backpost import db
    rank = db.last_rank(con, playlist, account_id=player_id) if player_id else None
    if rank is None:
        signed = _signed_in_player_id()
        rank = db.last_rank(con, playlist, account_id=signed) if signed else None
    if rank is None:
        rank = db.last_rank(con, playlist)
    return rank


def current_band(con, playlist, player_id=None) -> str:
    """The own band for a playlist from the last detected reading (automatic only): the stored PsyNet
    tier's band, else the MMR thresholds (rows without a tier), else Champion. Lookup order as current_rank."""
    rank = current_rank(con, playlist, player_id)
    if rank is None:
        return "champion"
    return band_of_tier(rank[1]) or default_band(playlist, rank[0], thresholds())


def band_above(con, playlist, player_id=None) -> str | None:
    """The BAND_ORDER entry after the own band of a playlist (current_band's lookup), the band the Session card
    "This session and your usual" marks. None at the top band (ssl) and when the own band is unknown: no rank reading,
    or a reading with neither a known tier nor an MMR (current_band falls back to Champion there; this does not)."""
    rank = current_rank(con, playlist, player_id)
    if rank is None:
        return None
    own = band_of_tier(rank[1]) or (default_band(playlist, rank[0], thresholds()) if rank[0] is not None else None)
    if own not in BAND_ORDER:
        return None
    i = BAND_ORDER.index(own)
    return BAND_ORDER[i + 1] if i + 1 < len(BAND_ORDER) else None


def current_tier(con, playlist, player_id=None) -> int | None:
    """The stored PsyNet tier of the last reading (same lookup as current_band), None when unknown."""
    rank = current_rank(con, playlist, player_id)
    return rank[1] if rank is not None and band_of_tier(rank[1]) else None


def own_label(con, playlist, player_id=None) -> str:
    """The own rank's name: the tier name when the tier is known ("Champion II"), else the band label."""
    tier = current_tier(con, playlist, player_id)
    return TIER_NAMES.get(tier) or LABELS[current_band(con, playlist, player_id)]
