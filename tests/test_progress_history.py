"""Progress counts stored matches even without a live session."""
from datetime import timedelta

import pytest

import helpers_progress_page as hist
from backpost import db, progress


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    path = tmp_path_factory.mktemp("history") / "backpost.db"
    info = hist.build(path)
    con = db.connect(path)
    yield con, info
    con.close()


def ask(con, playlist, range_):
    return progress.progress(con, playlist, range_, now=hist.NOW)


def games_2v2(info):
    """(when, won) of every counted 2v2 match: the owner's games plus the two live-only ledger rows."""
    live = [(hist.NOW.replace(day=10, hour=21, minute=0), True), (hist.NOW.replace(day=10, hour=21, minute=10), False)]
    rows = [(w, won) for w, won, _ in info["games"][11]] + live
    return sorted(rows)


def test_history_counts_every_match_without_a_live_run(world):
    con, info = world
    assert con.execute("SELECT COUNT(*) FROM rl_sessions").fetchone()[0] == 0, "the history must not need a live run"
    assert progress.owner_id(con) == hist.OWNER
    p = ask(con, "2v2", "all")
    want = games_2v2(info)
    # the second account's 3 games and the abandoned game are out; the live-only win and loss are in; the ledger row
    # whose MatchGuid matches a stored game ("TWIN-0001" against "TWIN0001") counts once
    assert (p["games"], p["total_games"], p["with_replay"]) == (len(want), len(want), len(want) - 2)
    assert (p["record"]["wins"], p["record"]["losses"]) == (sum(w for _, w in want), sum(not w for _, w in want))
    assert p["record"]["rate"] == round(100 * sum(w for _, w in want) / len(want), 1)
    assert p["first"] == want[0][0].astimezone().date().isoformat() and p["empty"] is False and p["need"] == 0
    assert p["playlist"] == "2v2" and p["range"] == "all" and p["ranges"] == ["last20", "30d", "90d", "all"]


def test_ranges_cut_the_history(world):
    con, info = world
    want = games_2v2(info)
    assert ask(con, "2v2", "last20")["games"] == 20
    for range_, days in (("30d", 30), ("90d", 90)):
        start = hist.NOW - timedelta(days=days)
        p = ask(con, "2v2", range_)
        assert p["games"] == sum(1 for w, _ in want if w >= start), range_
        assert p["total_games"] == len(want)
    # the controller's old range word and any unknown word answer the default range
    assert ask(con, "2v2", "last8")["range"] == progress.DEFAULT_RANGE == "90d"
    assert ask(con, "4v4", "all")["playlist"] == "2v2"


def test_activity_buckets_hold_every_game(world):
    con, _ = world
    units = {}
    for range_ in progress.RANGES:
        p = ask(con, "2v2", range_)
        assert 0 < p["sessions"] <= p["games"], range_
        buckets = p["activity"]["buckets"]
        assert sum(b["games"] for b in buckets) == p["games"], range_
        assert sum(b["wins"] for b in buckets) == p["record"]["wins"], range_
        assert [b["start"] for b in buckets] == sorted(b["start"] for b in buckets)
        units[range_] = p["activity"]["unit"]
    assert units == {"last20": "day", "30d": "day", "90d": "week", "all": "month"}
    # empty weeks stay, so a gap shows as a gap: 90 days are 13 or 14 weeks
    assert len(ask(con, "2v2", "90d")["activity"]["buckets"]) in (13, 14)


def test_rank_series_and_change(world):
    from backpost import season_reset
    con, info = world
    p = ask(con, "2v2", "90d")
    rank = p["rank"]
    s24_ms = int(dict(season_reset.SEASON_CALENDAR)[24].timestamp() * 1000)
    values = [v for _, v in rank["series"]]
    after = [v for t, v in rank["series"] if t >= s24_ms]
    # the other account's 1500 reading stays out; the newest owner reading is the headline
    assert 1500 not in values and rank["value"] == info["mmr_last"] == values[-1]
    assert rank["season_start"] == s24_ms
    assert rank["readings"] == len(after) >= 2 and rank["first"] == after[0]
    assert rank["delta"] == after[-1] - after[0] and rank["label"] == "Champion II"
    assert [t for t, _ in rank["series"]] == sorted(t for t, _ in rank["series"])


def test_rank_change_names_its_start_when_readings_start_late(world):
    """Games from Aug 2024, MMR readings from 1 Sep 2026 across the season 24 start (23 Sep 2026): ranges that span
    the season start take `since` from the first reading at or after that start; ranges without a start inside take
    `since` from the first reading when it is later than the range's first game."""
    from datetime import datetime
    con, _ = world
    every = ask(con, "2v2", "all")["rank"]
    first_after = next(t for t, _ in every["series"] if t >= every["season_start"])
    assert every["since"] == datetime.fromtimestamp(first_after / 1000).astimezone().date().isoformat() == "2026-09-26"
    for playlist in ("2v2", "3v3"):
        for range_ in progress.RANGES:
            p = ask(con, playlist, range_)
            s_ms = p["rank"]["season_start"]
            if s_ms is not None:
                pts = [t for t, _ in p["rank"]["series"] if t >= s_ms]
                want = datetime.fromtimestamp(pts[0] / 1000).astimezone().date().isoformat() if pts else None
            else:
                day = datetime.fromtimestamp(p["rank"]["series"][0][0] / 1000).astimezone().date().isoformat()
                want = day if day > p["first"] else None
            assert p["rank"]["since"] == want, (playlist, range_, p["rank"]["since"])
    when = hist.NOW.astimezone()
    assert progress._rank(11, [(when, 1000, None), (when + timedelta(days=2), 1010, None)], None, hist.NOW,
                          first_game=when)["since"] is None, "a reading on the first game's day needs no since"


def test_one_mmr_reading_is_no_change(world):
    """One MMR reading is no change (never "±0 MMR, 1,120 to 1,120"): the delta needs two readings."""
    con, _ = world
    rank = ask(con, "3v3", "all")["rank"]
    assert (rank["value"], rank["readings"], rank["delta"]) == (1120, 1, None)


def test_rolling_means_start_full_at_the_range_start(world):
    from backpost import stat_list
    con, _ = world
    every = ask(con, "2v2", "all")
    ninety = ask(con, "2v2", "90d")
    last20 = ask(con, "2v2", "last20")
    key = stat_list.KEPT[0]
    trend_all = progress.stat_trend(con, "2v2", "all", key, now=hist.NOW)
    trend_last20 = progress.stat_trend(con, "2v2", "last20", key, now=hist.NOW)
    # the last 20 games' rolling win rate is the tail of the 90 days' one (both a window of 20 games): its first point
    # already averages 20 games
    assert ninety["games"] <= progress.WIN_LONG_FROM and ninety["record"]["window"] == last20["record"]["window"] == 20
    assert last20["record"]["rolling"] == ninety["record"]["rolling"][-20:]
    assert trend_last20["rolling"] == trend_all["rolling"][-len(trend_last20["rolling"]):]
    # on a long history the line starts once the window is full: the Win rate's first 19 games draw no point (39
    # when the range holds more than 150 games: a window of 40), a stat's first nine
    assert every["games"] > progress.WIN_LONG_FROM and every["record"]["window"] == 40
    assert len(every["record"]["rolling"]) == every["games"] - (40 - 1)
    assert len(trend_all["rolling"]) == trend_all["n"] - (progress.ROLL - 1)
    # a short history keeps every point
    assert progress._rolling([1.0, 0.0, 1.0]) == [1.0, 0.5, 0.67] and progress._rolling([1.0], settle=True) == [None]
