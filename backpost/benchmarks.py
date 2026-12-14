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


def load(cfg=None, path: str | Path = BENCHMARKS_FILE, con=None) -> dict[str, dict[int, Benchmark]]:
    """metric -> playlist_id -> Benchmark; cfg.benchmark_overrides values win. With `con`, every
    ranked playlist judges against the owner's own band median (own_band, band_values) for the metrics
    benchmarks.json has; metrics without a band median keep the GC value."""
    if con is not None:
        return own_band(load(cfg, path), cfg, con)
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


def own_band(benches, cfg, con) -> dict[str, dict[int, Benchmark]]:
    """`benches` (a load() result) re-judged against the own band's median (band_values of
    rank_benchmarks.current_band's band): for each ranked playlist, every metric that has a benchmark there and a band
    value gets that median; other metrics keep the GC value and cfg.benchmark_overrides entries still win."""
    from backpost import rank_benchmarks
    out = {metric: dict(per_playlist) for metric, per_playlist in benches.items()}
    for pl in sorted({pl for per_playlist in out.values() for pl in per_playlist}):
        if pl not in rank_benchmarks.PLAYLIST_LABELS:
            continue
        band = rank_benchmarks.current_band(con, pl)
        source = f"{rank_benchmarks.LABELS[band]} median"
        for metric, median in band_values(pl, band).items():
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
    the site file holds a shown value for; {} for a playlist or band the file lacks. Same unit as the games column
    (the site's: per game, percent 0-100, speed in uu/s, boost 0-100)."""
    from backpost import stat_list
    cell = stat_list.band_cell(playlist, band)
    return {m: float(cell[key]["median"]) for m, key in stat_list.REPLAY_KEYS.items() if key in cell}


def own_reference(con, playlist, band: str | None = None) -> dict | None:
    """The band's reference of one playlist: {band, label, values: {games column: median} (band_values), own_band,
    own_label}, or None when the playlist is not ranked 2v2/3v3 or the band has no value (every surface then stays on
    the GC avg). `band`: optional rank key from BAND_ORDER (invalid ignored; defaults to the player's own band)."""
    from backpost import rank_benchmarks
    if playlist not in rank_benchmarks.PLAYLIST_LABELS:
        return None
    own = rank_benchmarks.current_band(con, playlist)
    picked = band if isinstance(band, str) and band in rank_benchmarks.BAND_ORDER else None
    target = picked or own
    values = band_values(playlist, target)
    if not values:
        return None
    return {"band": target, "label": rank_benchmarks.LABELS[target], "values": values,
            "own_band": own, "own_label": rank_benchmarks.own_label(con, playlist)}
