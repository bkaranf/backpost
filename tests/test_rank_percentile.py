"""Tests for backpost.rank_percentile."""
from __future__ import annotations

import json
import logging
import math
import os
from datetime import date
from pathlib import Path

import pytest

from backpost import rank_percentile
from backpost.rank_percentile import TopShareResult, top_share


def _fixture_table(season: str = "f23", season_end: str = "2026-09-23") -> dict:
    return {
        "season": season,
        "season_end": season_end,
        "built_at": "2026-11-27T00:00:00+00:00",
        "source": "fixture",
        "playlists": {
            "10": {
                "tiers": [
                    ["bronze-1", 100, 1.0],
                    ["gold-1", 440, 0.70],
                    ["diamond-1", 800, 0.04142],
                    ["gc-1", 1160, 0.00046],
                    ["gc-2", 1220, 0.00020],
                    ["ssl", 1340, 0.00005],
                ]
            },
            "11": {
                "tiers": [
                    ["bronze-1", 100, 1.0],
                    ["gold-1", 460, 0.74882],
                    ["diamond-1", 820, 0.25547],
                    ["diamond-2", 900, 0.18539],
                    ["champion-3", 1300, 0.02647],
                    ["gc-1", 1420, 0.01355],
                    ["gc-2", 1560, 0.00486],
                    ["gc-3", 1700, 0.00155],
                    ["ssl", 1860, 0.00054],
                ]
            },
            "13": {
                "tiers": [
                    ["bronze-1", 0, 1.0],
                    ["gc-2", 1560, 0.00069],
                    ["gc-3", 1700, 0.00016],
                    ["ssl", 1860, 0.00003],
                ]
            },
        },
    }


def _write_table(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "rank_distribution.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_linear_interpolation_above_quarter_threshold(tmp_path: Path) -> None:
    table_path = _write_table(tmp_path, _fixture_table())
    # 2v2 diamond-1 (820, 0.25547 > 0.25) -> diamond-2 (900, 0.18539): linear midpoint
    res = top_share(11, 860, today=date(2026, 11, 27), table=table_path)
    assert res is not None
    assert res.upper_bound is False
    expected = (0.25547 + 0.18539) / 2.0
    assert math.isclose(res.share, expected, rel_tol=1e-9)


def test_below_bronze1_floor_returns_full_share_not_upper_bound(tmp_path: Path) -> None:
    table_path = _write_table(tmp_path, _fixture_table())
    res = top_share(11, 50, today=date(2026, 11, 27), table=table_path)
    assert res == TopShareResult(share=1.0, upper_bound=False)


@pytest.mark.parametrize(
    ("playlist", "ssl_floor", "above_ssl", "expected_share"),
    [
        (10, 1340, 1600, 0.00005),
        (11, 1860, 2400, 0.00054),
        (13, 1860, 2400, 0.00003),
    ],
)
def test_ssl_upper_bound_per_playlist(
    tmp_path: Path, playlist: int, ssl_floor: int, above_ssl: int, expected_share: float
) -> None:
    table_path = _write_table(tmp_path, _fixture_table())
    at_floor = top_share(playlist, ssl_floor, today=date(2026, 11, 27), table=table_path)
    above = top_share(playlist, above_ssl, today=date(2026, 11, 27), table=table_path)
    assert at_floor == TopShareResult(share=expected_share, upper_bound=True)
    assert above == TopShareResult(share=expected_share, upper_bound=True)


@pytest.mark.parametrize(
    ("playlist", "mmr", "expected_pct", "tol_pct"),
    [
        (10, 1190, 0.030, 0.002),
        (11, 1490, 0.811, 0.01),
        (13, 1630, 0.033, 0.002),
    ],
)
def test_study_midpoints_per_playlist(
    tmp_path: Path, playlist: int, mmr: int, expected_pct: float, tol_pct: float
) -> None:
    table_path = _write_table(tmp_path, _fixture_table())
    res = top_share(playlist, mmr, today=date(2026, 11, 27), table=table_path)
    assert res is not None
    assert res.upper_bound is False
    assert abs(res.share * 100.0 - expected_pct) < tol_pct


def test_empty_table_without_playlists_key_returns_none(tmp_path: Path) -> None:
    table_no_playlists = {
        "season": "f23",
        "season_end": "2026-09-23",
        "built_at": "2026-11-27T00:00:00+00:00",
        "source": "fixture",
    }
    table_path = _write_table(tmp_path, table_no_playlists)
    for playlist in (10, 11, 13):
        assert top_share(playlist, 1200, today=date(2026, 11, 27), table=table_path) is None
        assert top_share(playlist, 1200, today=date(2026, 11, 27), table=table_no_playlists) is None


def test_empty_playlist_tiers_returns_none(tmp_path: Path) -> None:
    empty_tiers = {
        "season": "f23",
        "season_end": "2026-09-23",
        "built_at": "2026-11-27T00:00:00+00:00",
        "source": "fixture",
        "playlists": {
            "10": {"tiers": []},
            "11": {"tiers": []},
            "13": {"tiers": []},
        },
    }
    table_path = _write_table(tmp_path, empty_tiers)
    for playlist in (10, 11, 13):
        assert top_share(playlist, 1200, today=date(2026, 11, 27), table=table_path) is None
        assert top_share(playlist, 1200, today=date(2026, 11, 27), table=empty_tiers) is None


@pytest.mark.parametrize("bad_playlist", [0, 6, 27, 28, "99", None, True])
def test_invalid_playlist_returns_none(tmp_path: Path, bad_playlist) -> None:
    table_path = _write_table(tmp_path, _fixture_table())
    assert top_share(bad_playlist, 1200, today=date(2026, 11, 27), table=table_path) is None


@pytest.mark.parametrize("bad_mmr", [None, float("nan"), float("inf"), float("-inf"), -1, -0.01, True, "1200"])
def test_invalid_mmr_returns_none(tmp_path: Path, bad_mmr) -> None:
    table_path = _write_table(tmp_path, _fixture_table())
    assert top_share(11, bad_mmr, today=date(2026, 11, 27), table=table_path) is None


def test_missing_json_returns_none_and_logs_one_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    missing = tmp_path / "does_not_exist.json"
    monkeypatch.setattr(rank_percentile, "DEFAULT_TABLE_PATH", missing)
    with caplog.at_level(logging.WARNING, logger="backpost.rank_percentile"):
        res = top_share(11, 1420, today=date(2026, 11, 27))
    assert res is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1


def test_unreadable_json_returns_none_and_logs_one_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{not valid json", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="backpost.rank_percentile"):
        res = top_share(11, 1420, today=date(2026, 11, 27), table=broken)
    assert res is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1


def test_continuity_at_tier_floor(tmp_path: Path) -> None:
    table_path = _write_table(tmp_path, _fixture_table())
    for floor_mmr, expected_share in [(820, 0.25547), (900, 0.18539), (1420, 0.01355), (1700, 0.00155)]:
        at_floor = top_share(11, floor_mmr, today=date(2026, 11, 27), table=table_path)
        just_below = top_share(11, floor_mmr - 1e-4, today=date(2026, 11, 27), table=table_path)
        just_above = top_share(11, floor_mmr + 1e-4, today=date(2026, 11, 27), table=table_path)
        assert at_floor is not None and just_below is not None and just_above is not None
        assert math.isclose(at_floor.share, expected_share, rel_tol=1e-9)
        assert abs(just_below.share - at_floor.share) < 1e-5
        assert abs(just_above.share - at_floor.share) < 1e-5


def test_monotonic_over_mmr_sweep(tmp_path: Path) -> None:
    table_path = _write_table(tmp_path, _fixture_table())
    prev = 2.0
    for mmr in range(0, 2001, 10):
        res = top_share(11, mmr, today=date(2026, 11, 27), table=table_path)
        assert res is not None
        assert res.share <= prev
        prev = res.share
    assert prev == 0.00054


@pytest.mark.parametrize(
    ("percent", "expected"),
    [
        (12.3, "12"),
        (10.0, "10"),
        (9.96, "10"),
        (1.355, "1.4"),
        (1.0, "1.0"),
        (0.996, "1.0"),
        (0.2165, "0.22"),
        (0.1, "0.10"),
        (0.0995, "0.10"),
        (0.054, "0.054"),
        (0.009, "0.009"),
        (0.005, "0.005"),
        (0.003, "0.003"),
    ],
)
def test_share_text_digits_of_the_top_line(percent: float, expected: str) -> None:
    """The exception to whole percents: 10 or more whole, 1 to 10 one decimal, 0.1 to 1
    two, under 0.1 three; a value that rounds into the next band takes that band's digits."""
    assert rank_percentile.share_text(percent) == expected


TIER = {"champion-3": 18, "gc-1": 19, "gc-2": 20, "gc-3": 21, "ssl": 22}


def test_shipped_table_holds_every_tier_of_each_playlist() -> None:
    """The shipped backpost/rank_distribution.json (review 2 carry): 22 tiers per playlist in PsyNet tier order
    (Bronze I = tier 1 ... Supersonic Legend = tier 22), floors rising and shares falling, the top end of Psyonix's
    Season 24 page, the season the table names, and a source that names the pages the numbers were read from."""
    table = rank_percentile.load_table()
    assert table is not None and table["season"] == "f24" and rank_percentile.table_season() == 24
    assert table["season_end"] == "2026-12-14"
    assert table["source"] == "https://www.rocketleague.com/rundown; https://rlstats.net/distribution"
    top = {"10": (1340, 0.000027), "11": (1860, 0.000373), "13": (1860, 0.000013)}
    for pl, (ssl_floor, ssl_share) in top.items():
        tiers = table["playlists"][pl]["tiers"]
        assert len(tiers) == 22 and tiers[0][:2] == ["bronze-1", 0] and tiers[-1][0] == "ssl", pl
        assert all(a[1] < b[1] and a[2] > b[2] for a, b in zip(tiers, tiers[1:])), pl
        assert (tiers[-1][1], tiers[-1][2]) == (ssl_floor, ssl_share), pl
    gc1 = {"11": (1420, 0.011985), "13": (1420, 0.002317), "10": (1160, 0.000404)}
    for pl, (floor, share) in gc1.items():
        assert table["playlists"][pl]["tiers"][TIER["gc-1"] - 1][1:] == [floor, share], pl


@pytest.mark.parametrize(("playlist", "text"), [(11, "7.1"), (13, "2.6")])
def test_season_24_readings_at_1100_mmr(playlist: int, text: str) -> None:
    """The expected readings of the Season 24 table: 2v2 at 1,100 MMR is Top 7.1%, 3v3 at 1,100 is Top 2.6%."""
    got = top_share(playlist, 1100, today=date(2026, 12, 29), current_season=25, games_played=10)
    assert got is not None and rank_percentile.share_text(got.share * 100) == text


def test_table_load_is_cached_and_a_fault_logs_once(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Review 2 carry: the table is read once per file state (a page answer does not read the disk again) and a
    missing table logs one warning, not one per answer; a changed file is read again."""
    path = _write_table(tmp_path, _fixture_table())
    first = rank_percentile.load_table(path)
    assert first is not None and rank_percentile.load_table(path) is first
    gone = tmp_path / "gone.json"
    with caplog.at_level(logging.WARNING, logger="backpost.rank_percentile"):
        for _ in range(3):
            assert top_share(11, 1420, today=date(2026, 11, 27), table=gone) is None
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1
    before = path.stat()
    path.write_text(json.dumps(_fixture_table(season="f24")), encoding="utf-8")
    # The cache key is (mtime_ns, size) and "f24" keeps the size; an NTFS rewrite inside one clock tick keeps the
    # old mtime, so the test sets the later mtime (one second on) that a real later write has
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    assert rank_percentile.load_table(path)["season"] == "f24"


@pytest.mark.parametrize(
    ("playlist", "mmr", "tier", "share", "upper"),
    [
        # Champion III at 1,435 MMR, over the GC I floor of 1,420: the tier keeps it at the
        # GC I floor share, "Top 1.2%", not the MMR's own share
        (11, 1435, TIER["champion-3"], 0.011985, False),
        # inside its tier: the MMR's own share
        (11, 1490, TIER["gc-1"], None, False),
        # a GC I reading under its floor (an old reading, a demotion shield): the tier's floor share at most
        (11, 1400, TIER["gc-1"], 0.011985, False),
        # at the division edge the floor share
        (11, 1420, TIER["gc-1"], 0.011985, False),
        # over the SSL floor with a GC III tier: the GC III's lowest share, never "Top <"
        (11, 1900, TIER["gc-3"], 0.000373, False),
        # a stored Supersonic Legend and above the top rank: the top floor, "Top < 0.037%"
        (11, 1800, TIER["ssl"], 0.000373, True),
        (11, 2400, None, 0.000373, True),
        (13, 2100, TIER["ssl"], 0.000013, True),
        (10, 1500, None, 0.000027, True),
    ],
)
def test_top_share_stays_inside_the_stored_tier(playlist, mmr, tier, share, upper) -> None:
    """With a stored tier the share stays between the tier's floor share and the next tier's, so
    the rank name and the line never disagree; no tier: the MMR alone."""
    got = rank_percentile.top_share_in_tier(playlist, mmr, tier, today=date(2026, 11, 13))
    plain = top_share(playlist, mmr, today=date(2026, 11, 13))
    assert got is not None and got.upper_bound is upper
    assert math.isclose(got.share, plain.share if share is None else share, rel_tol=1e-9), (got, plain)


def test_top_share_in_tier_hides_with_no_table_or_a_stale_one(tmp_path: Path) -> None:
    """No line: a stale table, an empty one, an MMR the table cannot place."""
    stale = _write_table(tmp_path, _fixture_table(season_end="2025-01-01"))
    assert rank_percentile.top_share_in_tier(11, 1435, 18, today=date(2026, 11, 13), table=stale) is None
    assert rank_percentile.top_share_in_tier(11, 1435, 18, today=date(2026, 11, 13),
                                             table={**_fixture_table(), "playlists": {}}) is None
    assert rank_percentile.top_share_in_tier(11, None, 18, today=date(2026, 11, 13)) is None


def test_next_season_wait_and_games_counter_gate(tmp_path: Path) -> None:
    """Season after the table's: hidden for 14 days without a counter, or while a stored counter is under 10;
    counter overrides the 14-day wait. Same season is shown; two seasons ahead is hidden; None uses age rule."""
    from datetime import datetime, timedelta, timezone
    table_path = _write_table(tmp_path, _fixture_table(season="f23", season_end="2026-09-23"))
    s24_start = datetime(2026, 9, 23, 16, 0, tzinfo=timezone.utc)
    # Season 25 against season 23 table: hidden
    assert top_share(11, 1490, today=datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc),
                     current_season=25, season_start=datetime(2026, 12, 14, 17, 0, tzinfo=timezone.utc),
                     table=table_path) is None
    # Season 24, no counter: 20 days after start shown, 10 days after start hidden, exact 14-day boundary
    assert top_share(11, 1490, today=s24_start + timedelta(days=20),
                     current_season=24, season_start=s24_start, table=table_path) is not None
    assert top_share(11, 1490, today=s24_start + timedelta(days=10),
                     current_season=24, season_start=s24_start, table=table_path) is None
    assert top_share(11, 1490, today=s24_start + timedelta(days=14) - timedelta(seconds=1),
                     current_season=24, season_start=s24_start, table=table_path) is None
    assert top_share(11, 1490, today=s24_start + timedelta(days=14),
                     current_season=24, season_start=s24_start, table=table_path) is not None
    # Season 24, stored counter decides over days: 9 hidden even 30 days in; 10 shown even 5 days in
    assert top_share(11, 1490, today=s24_start + timedelta(days=30),
                     current_season=24, season_start=s24_start, games_played=9, table=table_path) is None
    assert top_share(11, 1490, today=s24_start + timedelta(days=5),
                     current_season=24, season_start=s24_start, games_played=10, table=table_path) is not None
    # Season 23 against season 23 table: shown immediately
    s23_start = datetime(2026, 6, 10, 16, 0, tzinfo=timezone.utc)
    assert top_share(11, 1490, today=s23_start + timedelta(days=1),
                     current_season=23, season_start=s23_start, games_played=0, table=table_path) is not None
    # No current season: age rule as today
    assert top_share(11, 1490, today=date(2027, 3, 7), current_season=None, table=table_path) is not None
    assert top_share(11, 1490, today=date(2027, 3, 8), current_season=None, table=table_path) is None

