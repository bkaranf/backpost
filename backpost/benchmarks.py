"""Benchmarks from the packaged benchmarks.json plus config.yaml overrides."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

BENCHMARKS_FILE = Path(__file__).with_name("benchmarks.json")
OVERRIDE_SOURCE = "config.yaml override"
_RAW_CACHE: dict[str, tuple[tuple[int, int], dict]] = {}


def _load_raw(path: str | Path) -> dict:
    p = Path(path)
    key = str(p)
    st = p.stat()
    stamp = (st.st_mtime_ns, st.st_size)
    hit = _RAW_CACHE.get(key)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    with open(p, encoding="utf-8") as fh:
        raw = json.load(fh)
    _RAW_CACHE[key] = (stamp, raw)
    return raw


@dataclass(frozen=True)
class Benchmark:
    value: float
    higher_is_better: bool
    source: str
    url: str
    approximate: bool
    definition: str
    context_only: bool = False


def load(cfg=None, path: str | Path = BENCHMARKS_FILE, con=None, *,
         player_id=None) -> dict[str, dict[int, Benchmark]]:
    """metric -> playlist_id -> Benchmark; cfg.benchmark_overrides values win. With `con`, every
    ranked playlist judges against the own band median of the account `player_id` (own_band, band_values) for the
    metrics benchmarks.json has; metrics without a band median keep the GC value."""
    if con is not None:
        return own_band(load(cfg, path), cfg, con, player_id=player_id)
    raw = _load_raw(path)
    out: dict[str, dict[int, Benchmark]] = {}
    meta: dict[str, tuple[bool, str, bool]] = {}
    for metric, entry in raw.items():
        hib, definition = bool(entry["higher_is_better"]), str(entry.get("definition", ""))
        context_only = bool(entry.get("context_only", False))
        meta[metric] = (hib, definition, context_only)
        out[metric] = {
            int(pl): Benchmark(float(b["value"]), hib, str(b.get("source", "")), str(b.get("url", "")),
                               bool(b.get("approximate", True)), definition, context_only)
            for pl, b in entry["playlists"].items()
        }
    for metric, per_playlist in (getattr(cfg, "benchmark_overrides", None) or {}).items():
        hib, definition, context_only = meta.get(
            metric, (metric not in ("percent_defensive_half", "percent_zero_boost"), "", False))
        for pl, value in per_playlist.items():
            out.setdefault(metric, {})[int(pl)] = Benchmark(
                float(value), hib, OVERRIDE_SOURCE, "", True, definition, context_only)
    return out


def own_band(benches, cfg, con, *, player_id=None) -> dict[str, dict[int, Benchmark]]:
    """`benches` (a load() result) re-judged against the own band's median (band_values of
    rank_benchmarks.own_rank_key or current_band, of the account `player_id`): for each ranked playlist, every metric
    that has a benchmark there and a band value gets that median; other metrics keep the GC value and
    cfg.benchmark_overrides entries still win."""
    from backpost import rank_benchmarks
    out = {metric: dict(per_playlist) for metric, per_playlist in benches.items()}
    for pl in sorted({pl for per_playlist in out.values() for pl in per_playlist}):
        if pl not in rank_benchmarks.PLAYLIST_LABELS:
            continue
        band = (rank_benchmarks.own_rank_key(con, pl, player_id)
                or rank_benchmarks.current_band(con, pl, player_id))
        vals = band_values(pl, band)
        if not vals:
            base = rank_benchmarks.base_band(band)
            if base and base != band:
                band = base
                vals = band_values(pl, band)
        source = f"{rank_benchmarks.band_label(band)} median"
        for metric, median in vals.items():
            old = out.get(metric, {}).get(pl)
            if old is None or old.source == OVERRIDE_SOURCE:
                continue
            out[metric][pl] = Benchmark(median, old.higher_is_better, source, "", False,
                                        old.definition, old.context_only)
    return out


# --- the one band source ----------------------------------------------------------------------------------------------
# Every surface reads a band value from the stat site's computed stats per playlist and rank band (stat_list.band_cell
# over site_baseline.json, the store behind stat_list.band_baseline): by games column through band_values and
# own_reference, by site key through stat_list.band_baseline. The older rank_benchmarks medians (the 2026-11-14
# rank_medians.json pull) are read by no surface and no longer ship; a stat the site file has no value for shows no
# band value.

def band_values(playlist, band) -> dict[str, float]:
    """{games column: median} of one playlist and rank band: each games column (stat_list.REPLAY_KEYS) whose site key
    the site file holds a shown value for; {} for a playlist or band the file lacks. The site's unit: per game, percent
    0-100, speed in uu/s, boost 0-100. That is the games column's unit too, but not for `amount_stolen`: the median is
    per five minutes and the column is the match total, so report.shown_value gives no value to set against it."""
    from backpost import stat_list
    cell = stat_list.band_cell(playlist, band)
    return {m: float(cell[key]["median"]) for m, key in stat_list.REPLAY_KEYS.items() if key in cell}


def own_reference(con, playlist, band: str | None = None, *, player_id=None) -> dict | None:
    """The band's reference of one playlist: {band, label, values: {games column: median} (band_values), own_band,
    own_label, rank_known}, or None when the playlist is not ranked or the band has no value (every surface then stays
    on the GC avg). `player_id`: the account that played the match (rank_benchmarks.current_rank); `band`: optional
    whole band or exact step key (invalid ignored; defaults to that account's own rank)."""
    from backpost import rank_benchmarks
    if playlist not in rank_benchmarks.PLAYLIST_LABELS:
        return None
    rank = rank_benchmarks.current_rank(con, playlist, player_id=player_id)
    own_key = rank_benchmarks.rank_key_from(playlist, rank)
    known = own_key is not None
    own = own_key or "champion"
    picked = band if rank_benchmarks.is_valid_band(band) else None
    target = picked or own
    values = band_values(playlist, target)
    if not values:
        base = rank_benchmarks.base_band(target)
        if base and base != target:
            target = base
            values = band_values(playlist, target)
    if not values:
        return None
    own_out = own if band_values(playlist, own) else (rank_benchmarks.base_band(own) or own)
    return {"band": target, "label": rank_benchmarks.band_label(target), "values": values,
            "own_band": own_out, "own_label": rank_benchmarks.known_own_label(con, playlist, player_id),
            "rank_known": known}
