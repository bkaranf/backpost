"""A band file for tests. Every surface reads its band value through benchmarks.band_values / own_reference or
stat_list.band_baseline, which read the stat site's computed stats (stat_list.band_cell over stat_list.BASELINE_FILE). A test
that needs given band medians writes them here; a test of the GC fallback points the file at nothing."""
import json
from itertools import count

from backpost import stat_list

BUILT_AT = "2026-11-17T08:50:26+00:00"
_SEQ = count(1)


def use(monkeypatch, tmp_path, bands=None, built_at=BUILT_AT):
    """Point stat_list.BASELINE_FILE at a new file holding `bands` ({playlist: {band: {games column or site key:
    median}}}; a games column maps to its site key by stat_list.REPLAY_KEYS). None: no file, so no band value anywhere
    (the GC fallback). A new path each call: baseline_data caches per path and file time. Returns the path."""
    path = tmp_path / f"band-file-{next(_SEQ)}.json"
    if bands is not None:
        def cell(v):
            pad = max(abs(float(v)) * 0.2, 1.0)  # a p25-p75 spread for the highlight scale
            return {"median": float(v), "p25": float(v) - pad, "p75": float(v) + pad, "n": 600}
        playlists = {str(pl): {band: {"n_replays": 200, "stats": {stat_list.REPLAY_KEYS.get(k, k): cell(v)
                                                                   for k, v in values.items()}}
                               for band, values in per.items()}
                     for pl, per in bands.items()}
        path.write_text(json.dumps({"built_at": built_at, "playlists": playlists}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    return path


def shown(values: dict) -> dict:
    """The games columns of `values` a band file can hold (the site set hides bpm and avg_amount)."""
    return {k: float(v) for k, v in values.items()
            if k in stat_list.REPLAY_KEYS and stat_list.REPLAY_KEYS[k] in stat_list.SHOWN}
