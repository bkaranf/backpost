"""Engine edges on the shipped table: the share at each division edge, the top of the table, an empty or stale
table (the line hides), a playlist with no MMR yet, and a table out of order (the line hides, never a false value)."""
from __future__ import annotations

import logging
import math
from datetime import date, datetime

import pytest

from backpost import progress, rank_percentile
from backpost.rank_percentile import TopShareResult, top_share

TODAY = date(2026, 11, 28)
NOW = datetime(2026, 11, 28, 12, 0)
GC1, GC2, GC3, SSL = 19, 20, 21, 22


def _tiers(pl: str) -> list[list]:
    table = rank_percentile.load_table()
    assert table is not None
    return table["playlists"][pl]["tiers"]


def _option_b(m: float, lo: list, hi: list) -> float:
    """The study 5.1 option B, written again here so the engine is checked against an independent sum."""
    t = (m - lo[1]) / (hi[1] - lo[1])
    if lo[2] <= 0.25:
        return lo[2] * (hi[2] / lo[2]) ** t
    return lo[2] + t * (hi[2] - lo[2])


@pytest.mark.parametrize("pl", ["10", "11", "13"])
@pytest.mark.parametrize("tier", [16, 17, 18, GC1, GC2, GC3])
def test_share_at_each_division_edge_falls_inside_its_tier(pl: str, tier: int) -> None:
    """Four divisions per tier, each a quarter of the tier's MMR span: at each division floor the share is the option B
    value, it falls from division to division, and it stays between the tier's floor share and the next tier's."""
    tiers = _tiers(pl)
    lo, hi = tiers[tier - 1], tiers[tier]
    prev = math.inf
    for div in range(4):
        mmr = lo[1] + div * (hi[1] - lo[1]) / 4
        got = top_share(int(pl), mmr, today=TODAY)
        assert got is not None and got.upper_bound is False
        assert math.isclose(got.share, _option_b(mmr, lo, hi), rel_tol=1e-9)
        assert hi[2] < got.share <= lo[2] and got.share < prev, (pl, tier, div, got)
        prev = got.share
        assert rank_percentile.top_share_in_tier(int(pl), mmr, tier, today=TODAY) == got
    # the next tier's floor is its own share: no jump at the edge
    assert top_share(int(pl), hi[1], today=TODAY).share == hi[2]


@pytest.mark.parametrize(
    ("pl", "mmr", "tier", "text"),
    [
        # rlstats division floors (study 2.3): 2v2 GC1 Div I at 1,420 is the GC1 floor share, 1.1985 %
        (11, 1420, GC1, "1.2"),
        (11, 1490, GC1, "0.70"),
        (11, 1831, GC3, "0.046"),
        (13, 1436, GC1, "0.20"),
        (10, 1160, GC1, "0.040"),
        (10, 1336, GC3, "0.003"),
    ],
)
def test_rank_top_digits_at_division_floors(pl: int, mmr: int, tier: int, text: str) -> None:
    got = progress.rank_top(pl, mmr, tier, NOW)
    assert got is not None and got["floor"] is False and got["season"] == 24
    assert got["text"] == text


@pytest.mark.parametrize(("pl", "ssl_floor", "text"), [(10, 1340, "0.003"), (11, 1860, "0.037"), (13, 1860, "0.001")])
def test_top_of_the_table_reads_under_the_top_floor(pl: int, ssl_floor: int, text: str) -> None:
    """At and above the Supersonic Legend floor: no value under the top floor, "Top < X%" (floor True)."""
    for mmr in (ssl_floor, ssl_floor + 1, ssl_floor + 900):
        got = progress.rank_top(pl, mmr, SSL, NOW)
        assert got is not None and got["floor"] is True and got["text"] == text, (pl, mmr, got)
        plain = progress.rank_top(pl, mmr, None, NOW)
        assert plain == got
    # one point under the floor: a real value over the top floor, not "Top <"
    under = progress.rank_top(pl, ssl_floor - 1, GC3, NOW)
    assert under is not None and under["floor"] is False and under["share"] >= got["share"]
    exact = top_share(pl, ssl_floor - 1, today=TODAY)
    assert exact.upper_bound is False and exact.share > _tiers(str(pl))[-1][2]


def test_no_mmr_yet_gives_no_line() -> None:
    assert progress.rank_top(11, None, None, NOW) is None
    assert rank_percentile.top_share_in_tier(11, None, GC1, today=TODAY) is None


def test_one_playlist_without_tiers_hides_only_that_line() -> None:
    table = rank_percentile.load_table()
    partial = {**table, "playlists": {k: v for k, v in table["playlists"].items() if k != "10"}}
    assert top_share(10, 1200, today=TODAY, table=partial) is None
    assert top_share(11, 1490, today=TODAY, table=partial) is not None
    assert top_share(13, 1490, today=TODAY, table=partial) is not None


@pytest.mark.parametrize(
    "change",
    [
        {"season_end": None},
        {"season_end": "not a date"},
        {"season_end": "2026-06-15"},  # 166 days before 2026-11-28
    ],
)
def test_stale_or_undated_table_hides_the_line(change: dict) -> None:
    table = {**rank_percentile.load_table(), **change}
    if change["season_end"] is None:
        table.pop("season_end")
    for pl in (10, 11, 13):
        assert top_share(pl, 1490, today=TODAY, table=table) is None
        assert rank_percentile.top_share_in_tier(pl, 1490, GC1, today=TODAY, table=table) is None


def test_shipped_table_is_fresh_on_the_last_valid_day_and_stale_on_the_next() -> None:
    # season_end 2026-12-14 + 165 days = 2027-05-28
    assert top_share(11, 1490, today=date(2027, 5, 28)) is not None
    assert top_share(11, 1490, today=date(2027, 5, 29)) is None
    assert progress.rank_top(11, 1490, GC1, datetime(2027, 5, 29, 9, 0), season=None) is None
    # season numbers: the next season keeps it, two seasons on hides it; an unreadable season hides it
    assert top_share(11, 1490, today=TODAY, current_season="f25") is not None
    assert top_share(11, 1490, today=TODAY, current_season=26) is None
    assert top_share(11, 1490, today=TODAY, current_season="next") is None


@pytest.mark.parametrize(
    "rows",
    [
        # a floor that does not rise
        [["bronze-1", 0, 1.0], ["gc-1", 1420, 0.01355], ["gc-2", 1420, 0.00486], ["ssl", 1860, 0.00054]],
        # a floor that falls
        [["bronze-1", 0, 1.0], ["gc-1", 1560, 0.01355], ["gc-2", 1420, 0.00486], ["ssl", 1860, 0.00054]],
        # a share that rises
        [["bronze-1", 0, 1.0], ["gc-1", 1420, 0.00486], ["gc-2", 1560, 0.01355], ["ssl", 1860, 0.00054]],
        # a share that stays
        [["bronze-1", 0, 1.0], ["gc-1", 1420, 0.01355], ["gc-2", 1560, 0.01355], ["ssl", 1860, 0.00054]],
    ],
)
def test_table_out_of_order_hides_the_line(rows: list, caplog: pytest.LogCaptureFixture) -> None:
    table = {**rank_percentile.load_table(), "playlists": {"11": {"tiers": rows}}}
    with caplog.at_level(logging.WARNING, logger="backpost.rank_percentile"):
        for mmr in (500, 1490, 1700, 2000):
            assert top_share(11, mmr, today=TODAY, table=table) is None
            assert rank_percentile.top_share_in_tier(11, mmr, GC1, today=TODAY, table=table) is None
    assert any("out of order" in r.getMessage() for r in caplog.records)


def test_below_the_lowest_floor_is_the_whole_base() -> None:
    table = {**rank_percentile.load_table(), "playlists": {"11": {"tiers": [["bronze-1", 100, 1.0],
                                                                            ["ssl", 1860, 0.00054]]}}}
    assert top_share(11, 40, today=TODAY, table=table) == TopShareResult(share=1.0, upper_bound=False)


def test_a_floor_share_of_exactly_a_quarter_steps_log_linearly() -> None:
    # The study's option B: a floor whose share is 0.25 or less steps log-linearly to the next floor (the 0.25
    # floor included); a larger share steps linearly (_option_b above)
    table = {**rank_percentile.load_table(), "playlists": {"11": {"tiers": [["bronze-1", 0, 1.0],
                                                                            ["diamond-1", 1000, 0.25],
                                                                            ["ssl", 1200, 0.01]]}}}
    got = top_share(11, 1100, today=TODAY, table=table)
    # halfway from 0.25 to 0.01: 0.25 x (0.01 / 0.25) ** 0.5 = 0.05 (a linear step gives 0.13)
    assert got is not None and got.upper_bound is False and got.share == pytest.approx(0.05)
