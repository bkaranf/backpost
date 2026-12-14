"""Verify Pacifist Labs values/attributions are removed and shipped baseline data stays intact."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CHECKED_FILES = (
    "backpost/benchmarks.json",
    "THIRD_PARTY_NOTICES.md",
    "PRIVACY.md",
    "README.md",
)

EXPECTED_BENCHMARK_METRICS = (
    "goals",
    "shots",
    "saves",
    "assists",
    "score",
    "bpm",
    "bcpm",
    "avg_speed",
    "percent_supersonic_speed",
    "percent_behind_ball",
    "percent_defensive_half",
)

SSL_BASELINE_MAP = {
    "avg_speed": "movement.avg_speed",
    "percent_supersonic_speed": "movement.percent_supersonic_speed",
    "percent_behind_ball": "positioning.percent_behind_ball",
}

EXPECTED_BANDS = (
    "bronze",
    "silver",
    "gold",
    "platinum",
    "diamond",
    "champion",
    "grand-champion",
    "ssl",
)


def test_no_pacifist_references_in_shipped_files():
    for rel in CHECKED_FILES:
        text = (ROOT / rel).read_text(encoding="utf-8").lower()
        assert "pacifist.ac" not in text, f"Found pacifist.ac in {rel}"
        assert "pacifist" not in text, f"Found pacifist in {rel}"


def test_benchmarks_json_valid_and_uses_site_baseline_ssl_medians():
    benchmarks = json.loads((ROOT / "backpost/benchmarks.json").read_text(encoding="utf-8"))
    baseline = json.loads((ROOT / "backpost/site_baseline.json").read_text(encoding="utf-8"))

    assert len(benchmarks) == 11
    for metric in EXPECTED_BENCHMARK_METRICS:
        assert metric in benchmarks, f"Missing metric {metric}"
        playlists = benchmarks[metric]["playlists"]
        assert "11" in playlists and "13" in playlists, f"Missing playlists for {metric}"

    ssl_stats = baseline["playlists"]["11"]["ssl"]["stats"]
    for bench_key, baseline_key in SSL_BASELINE_MAP.items():
        expected = round(ssl_stats[baseline_key]["median"], 2)
        entry = benchmarks[bench_key]["playlists"]["11"]
        assert entry["value"] == expected, f"{bench_key}: {entry['value']} != {expected}"
        assert "SSL" in entry["source"], f"{bench_key}: source missing SSL label"


def test_shipped_baseline_and_rank_files_intact():
    for rel in (
        "backpost/site_baseline.json",
        "backpost/rank_distribution.json",
        "backpost/rank_thresholds.json",
    ):
        path = ROOT / rel
        assert path.is_file(), f"Missing {rel}"
        data = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(data, dict) and data, f"Empty or invalid JSON in {rel}"

    baseline = json.loads((ROOT / "backpost/site_baseline.json").read_text(encoding="utf-8"))
    for playlist_id in ("11", "13"):
        bands = baseline["playlists"][playlist_id]
        for band in EXPECTED_BANDS:
            assert band in bands, f"Missing band {band} in playlist {playlist_id}"
            assert bands[band]["stats"], f"Empty stats for {band} in playlist {playlist_id}"
