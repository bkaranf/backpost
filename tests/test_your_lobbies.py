"""The "Your lobbies" choice of the rank row (owner-approved plan, 2026-12-24): the kept stats of the other players in
the user's ranked matches of one mode this season, as a median on the match page and as an average on Session and
Progress (owner's pick, 2026-12-24). No account of the user counts, one player counts with the six newest matches, a
missing stat is skipped, and under 50 matches there are no numbers."""
import sqlite3
from datetime import timedelta

import pytest

from backpost import config, db, lobby_baseline, progress, session_data, stat_list, stat_views
from helpers_lobbies import ME, NOW, SEASON_START, SECOND, SINCE, Lobbies, app_over, tabs

SUPERSONIC = "movement.percent_supersonic_speed"
LOW_AIR = "movement.percent_low_air"


@pytest.fixture
def world(tmp_path):
    made = Lobbies(tmp_path / "backpost.db")
    yield made
    made.con.close()


def read(world, playlist=11, account=ME, ticked=None):
    return lobby_baseline.read(world.con, playlist, account, NOW, player_ids=ticked)


def test_the_numbers_are_the_median_and_the_average_of_the_other_players(world):
    world.matches(50, values=(10.0, 11.0, 14.0), seconds=400.0)
    got = read(world)
    # 10, 11 and 14: the middle is 11 and 35 / 3 is 11.667. The user's 95 would make them 12.5 and 32.5
    assert got.median == pytest.approx(dict.fromkeys(stat_list.KEPT, 11.0))
    assert got.average == pytest.approx(dict.fromkeys(stat_list.KEPT, 11.667), abs=0.001)
    assert (got.mode, got.matches, got.players, got.since) == ("2v2", 50, 150, SINCE.isoformat())


@pytest.mark.parametrize("known_by", ["a match of its own", "a rank read", "a live match"])
def test_no_account_of_the_user_counts(world, known_by):
    """The user played half of the matches with the second account beside them."""
    if known_by == "a match of its own":
        world.match({"Epic:p0": 10.0}, me=SECOND, when=SEASON_START - timedelta(days=30))
        world.when = SEASON_START + timedelta(hours=1)
    elif known_by == "a rank read":
        db.insert_mmr(world.con, 11, 900, "psynet", account_id=SECOND, tier=15, division=1)
    else:
        world.con.execute("INSERT INTO matches (match_guid, playlist, player_id, outcome, started_at, ended_at) "
                          "VALUES ('AA', 11, ?, 'win', '2026-12-01T10:00:00+00:00', '2026-12-01T10:05:00+00:00')",
                          (SECOND,))
    for i in range(50):
        mate = {SECOND.upper().replace("EPIC", "Epic"): 90.0} if i % 2 else {f"Epic:mate{i}": 11.0}
        world.match({f"Epic:a{i}": 10.0, f"Epic:b{i}": 14.0, **mate})
    got = read(world)
    # 50 tens, 25 elevens and 50 fourteens; with the 25 nineties the middle is 12.5
    assert got.median[SUPERSONIC] == 11.0 and got.players == 125


def test_an_account_ticked_in_setup_makes_no_50th_match(world):
    """The database holds no match and no rank read of the second account: until the user ticks it in Setup, it reads
    as any other player."""
    world.matches(49, values=(20.0,), playlist=10)
    world.match({SECOND: 90.0}, playlist=10)
    assert (read(world, 10).matches, read(world, 10).ready) == (50, True)
    ticked = [ME, SECOND.upper()]
    got = read(world, 10, ticked=ticked)
    assert (got.matches, got.players, got.ready) == (49, 49, False)
    world.matches(1, values=(20.0,), playlist=10)
    got = read(world, 10, ticked=ticked)
    assert (got.matches, got.players, got.median[SUPERSONIC]) == (50, 50, 20.0)


@pytest.mark.parametrize("named_by", ["a rank read", "the match history"])
def test_an_account_that_another_mode_names_leaves_at_once(world, named_by):
    for i in range(50):
        world.match({SECOND: 90.0, f"Epic:a{i}": 10.0, f"Epic:b{i}": 14.0})
    assert read(world).players == 101
    if named_by == "a rank read":
        db.insert_mmr(world.con, 13, 900, "psynet", account_id=SECOND, tier=15, division=1)
    else:
        world.con.execute("INSERT INTO psynet_matches (match_key, guid, account_id, playlist, entry, first_seen, "
                          "last_seen) VALUES ('k', 'g', ?, 13, '{}', '2026-12-20', '2026-12-20')", (SECOND,))
    world.con.commit()
    assert read(world).players == 100


def test_a_player_counts_with_the_six_newest_matches(world):
    """A mate of all 50 matches, at 0 in the first 44 and at 100 in the last 6; the opponents of match i are at i."""
    for i in range(1, 51):
        world.match({"Epic:mate": 100.0 if i > 44 else 0.0, f"Epic:a{i}": float(i), f"Epic:b{i}": float(i)})
    got = read(world)
    # 100 opponents and six hundreds: the middle is 27. All 50 of the mate give 16, the six oldest give 24.
    assert got.median[SUPERSONIC] == 27.0 and got.players == 101
    # The opponents add up to 2 x 1,275 and the mate to 600: 3,150 / 106. All 50 of the mate give 3,150 / 150 = 21.
    assert got.average[SUPERSONIC] == pytest.approx(29.717, abs=0.001)


def test_only_matches_of_this_season_count(world):
    world.matches(30, values=(80.0, 80.0), when=None)
    assert read(world).matches == 30
    before = SEASON_START - timedelta(minutes=10)
    world.match({"Epic:old1": 80.0}, when=before)
    world.match({"Epic:old2": 80.0}, when=SEASON_START)
    got = read(world)
    assert (got.matches, got.players) == (31, 61), "the match at the season's start counts, the one before it does not"


def test_only_matches_of_the_mode_count(world):
    world.matches(50, values=(10.0, 10.0, 10.0))
    world.matches(50, values=(20.0,) * 5, playlist=13)
    world.matches(60, values=(30.0, 30.0, 30.0), playlist=2)  # casual 2v2
    assert (read(world).matches, read(world).median[SUPERSONIC]) == (50, 10.0)
    assert (read(world, 13).mode, read(world, 13).median[SUPERSONIC]) == ("3v3", 20.0)
    assert read(world, 10).matches == 0 and not read(world, 10).ready
    assert read(world, 2) is None, "a playlist without ranks has no such button"


def test_the_50th_match_brings_the_numbers(world):
    world.matches(49)
    got = lobby_baseline.choice(world.con, 11, ME, NOW)
    assert (got["numbers"], got["matches"], got["need"]) == (False, 49, 50)
    assert not lobby_baseline.picked(world.con, "lobbies", 11, ME, NOW)
    assert lobby_baseline.baseline(world.con, 11, ME, NOW) is None
    world.matches(1)
    got = lobby_baseline.choice(world.con, 11, ME, NOW)
    assert (got["numbers"], got["matches"]) == (True, 50)
    assert lobby_baseline.picked(world.con, "lobbies", 11, ME, NOW)
    assert lobby_baseline.baseline(world.con, 11, ME, NOW)["values"][SUPERSONIC] == 12.0


def test_a_missing_stat_is_skipped_and_a_real_zero_counts(world):
    """Low air: the first 30 matches hold it for one player of two, the last 20 for both, at 0 for one of them."""
    for i in range(50):
        world.match({f"Epic:a{i}": {SUPERSONIC: 10.0, LOW_AIR: 40.0},
                     f"Epic:b{i}": {SUPERSONIC: 14.0} if i < 30 else {SUPERSONIC: 14.0, LOW_AIR: 0.0}})
    got = read(world)
    # 50 forties and 20 real zeros: 40 and 2,000 / 70. The 30 missing ones read as 0 would make both 20, and a reader
    # that drops the real zeros would make both 40.
    assert got.median == {SUPERSONIC: 12.0, LOW_AIR: 40.0}
    assert got.average == pytest.approx({SUPERSONIC: 12.0, LOW_AIR: 28.571}, abs=0.001)
    assert world.con.execute("SELECT COUNT(*) FROM stat_values WHERE stat_key = ? AND value = 0", (LOW_AIR,)
                             ).fetchone()[0] == 20


def test_the_matches_are_those_of_the_users_own_averages(world):
    """A match cut short and an abandoned one are out of the user's averages (matches.average_out), so out of these."""
    world.matches(50)
    world.match({"Epic:short": 99.0}, seconds=120.0)
    left = world.match({"Epic:left": 99.0})
    world.con.execute("INSERT INTO matches (match_guid, playlist, player_id, outcome, game_id, started_at, ended_at) "
                      "VALUES ('BB', 11, ?, 'abandoned', ?, '2026-12-20T10:00:00+00:00', '2026-12-20T10:05:00+00:00')",
                      (ME, left))
    world.con.commit()
    got = read(world)
    assert (got.matches, got.players) == (50, 100)


def test_1v1_holds_the_stats_that_1v1_shows(world):
    world.matches(50, values=(20.0,), playlist=10)
    got = read(world, 10)
    assert got.mode == "1v1" and got.median[SUPERSONIC] == 20.0
    assert "positioning.avg_distance_to_mates" not in got.median


@pytest.mark.parametrize("fault", ["the stats", "the state of the data"])
def test_a_failed_read_costs_the_choice_and_not_the_page(world, monkeypatch, fault):
    """A page reads the lobbies beside its own numbers, so a fault there must not take the page with it."""
    world.matches(50)
    if fault == "the stats":
        world.con.execute("ALTER TABLE stat_values RENAME TO away")
    else:
        def no_disk(*_args):
            raise sqlite3.OperationalError("disk I/O error")
        monkeypatch.setattr(progress, "_stamp", no_disk)
    logged = []
    monkeypatch.setattr(lobby_baseline, "warn", lambda *args, **kwargs: logged.append(args))
    assert lobby_baseline.choice(world.con, 11, ME, NOW) is None
    assert lobby_baseline.picked(world.con, "lobbies", 11, ME, NOW) is False
    assert logged, "the fault reaches the log"


# ---------------------------------------------------------------- the pages

@pytest.fixture
def pages(tmp_path):
    with app_over(tmp_path) as got:
        yield got


def rank_median(key, averages=False):
    return stat_list.band_cell(11, "champion-1", averages=averages)[key]["median"]


def test_the_match_page_compares_with_single_matches_of_the_lobbies(pages):
    pages.fiftieth()
    page, stats = pages.api.match(pages.ids[-1], "lobbies"), pages.api.match_stats(pages.ids[-1], "lobbies")
    rank, table = page["rank"], page["table"]
    assert rank["lobbies"] == {"key": "lobbies", "label": "Your lobbies", "numbers": True, "matches": 50, "need": 50,
                               "players": 150, "since": SINCE.isoformat()}
    assert (rank["used"], rank["used_label"], rank["own"]) == ("lobbies", "Your lobbies", "champion-1")
    assert not any(item["used"] for item in rank["picker"])
    assert table["band_label"] == "Your lobbies" and stats["baseline_label"] == "Your lobbies · 2v2 median"
    # 25 is inside the middle half of 10, 20 and 60 (10 to 60), so no side for a stat with a better side
    row = next(r for r in table["rows"] if r["key"] == SUPERSONIC)
    assert (row["band_text"], row["band_diff_text"], row["side"]) == ("20%", "+5", "neutral")
    assert set(stats["baseline"].values()) == {20.0}
    tiles = [tile["band_label"] for tile in page["highlights"]]
    assert tiles == ["Your lobbies"] * 3
    assert all("band_date" not in tile and "band_replay_dates" not in tile for tile in page["highlights"])


def test_positioning_and_speed_show_no_rank_number_under_the_lobbies_name(pages):
    """The lobbies hold the kept stats alone: of the rows of this tab, Supersonic."""
    pages.fiftieth()
    pages.con.execute("UPDATE games SET percent_defensive_half = 60, percent_behind_ball = 70, "
                      "percent_supersonic_speed = 25")
    pages.con.commit()
    got = tabs(pages.con, pages.ids[-1], "lobbies")
    assert got["positioning"]["title"] == "You spent 60% of play in your own half"
    assert [(r["ref"], r["ref_value"], r["diff_text"]) for r in got["positioning"]["rows"]] == [("", None, None)] * 2
    assert [t["ref"] for t in got["positioning"]["trends"]] == ["Last 10 matches"] * 2
    assert [(b["key"], b["ref_pct"], b["diff_text"]) for b in got["speed"]["bars"]] == [
        ("slow", None, None), ("boost", None, None), ("supersonic", "20%", "+5")]


def test_session_compares_with_the_lobby_average_and_gives_it_no_side(pages):
    pages.fiftieth()
    got = stat_views.session_usual(pages.con, pages.ids[-5:], band={"2v2": "lobbies"})
    assert got["lobbies"]["numbers"] is True
    assert (got["band"]["key"], got["band"]["label"], got["band"]["own_label"]) == ("lobbies", "Your lobbies",
                                                                                 "Champion I")
    assert got["sorts"][0] == {"key": "rank", "label": "Your lobbies"}
    row = next(r for r in got["rows"] if r["key"] == SUPERSONIC)
    assert (row["band_text"], row["side"]) == ("30%", None), "10, 20 and 60: the median is 20"


def test_progress_draws_one_line_and_a_gap_without_a_colour(pages):
    pages.fiftieth()
    asked = dict(now=NOW, band="lobbies", player_ids=[ME, SECOND])
    page = progress.progress(pages.con, "2v2", "all", **asked)
    assert (page["band"], page["compare"], page["own_band"]) == ("lobbies", "lobbies", "champion-1")
    assert page["lobbies"]["matches"] == 50
    trend = progress.stat_trend(pages.con, "2v2", "all", SUPERSONIC, **asked)
    assert trend["bands"] == [{"label": "Your lobbies average", "rank": "Your lobbies", "lo": 30.0, "hi": 30.0}]
    assert trend["better"] is None, "the chart line stays white"
    peers = stat_views.band_position(pages.con, "2v2", "all", **asked)
    row = next(s for s in peers["stats"] if s["key"] == SUPERSONIC)
    assert (row["mean_text"], row["median_text"], row["gap_text"]) == ("25%", "30%", "−5")
    assert (row["lo_text"], row["hi_text"], row["place"], row["side"]) == (None, None, None, None)
    assert len(peers["stats"]) == len(stat_list.KEPT)


def test_the_trend_lists_measure_the_move_against_the_lobby_average(pages):
    """The user went from 15 to 25, and the average is 30: nearer. Against the median of 20 the move would be in no
    list, and the Champion I median of Supersonic is under 15, so against that rank the same move leads away."""
    pages.fiftieth()
    lists = {band: progress.progress(pages.con, "2v2", "all", now=NOW, band=band, player_ids=[ME])["moving"]
             for band in (None, "lobbies")}
    assert rank_median(SUPERSONIC, averages=True) < 15
    assert SUPERSONIC in {r["key"] for r in lists[None]["away"]}
    assert (lists["lobbies"]["state"], lists["lobbies"]["base_label"]) == ("ready", "Your lobbies")
    assert [(r["before"], r["now"], r["base"]) for r in lists["lobbies"]["toward"] if r["key"] == SUPERSONIC] == [
        (15.0, 25.0, 30.0)]


def test_an_account_ticked_in_setup_counts_on_no_page(pages, monkeypatch):
    """The second account is ticked in Setup alone, and met the user in six matches. The strangers are at 10, 20 and 60
    in 50 matches and at 30 in 25: 50 values of each, a median of 25 and an average of 30. The six of the second account
    would move them to 30 and to 32."""
    pages.fiftieth()
    for i in range(25):
        others = {f"Epic:q{i}a": 30.0, f"Epic:q{i}b": 30.0, **({SECOND: 99.0} if i < 6 else {})}
        pages.ids.append(pages.match(others, mine=60.0 if i == 24 else 25.0 + i % 2))
    last = pages.ids[-1]
    match, stats = pages.api.match(last, "lobbies"), pages.api.match_stats(last, "lobbies")
    row = next(r for r in match["table"]["rows"] if r["key"] == SUPERSONIC)
    assert row["band_text"] == "25%"
    assert [tile["band_median"] for tile in match["highlights"]] == [25] * 3
    assert set(stats["baseline"].values()) == {25.0}
    assert tabs(pages.con, last, "lobbies")["speed"]["bars"][2]["ref_pct"] == "25%"
    trend = pages.api.progress_trend("2v2", "all", SUPERSONIC, "lobbies")
    assert trend["bands"][0]["lo"] == 30.0
    progress_page = pages.api.progress("2v2", "all", "lobbies")
    row = next(s for s in progress_page["band_position"]["stats"] if s["key"] == SUPERSONIC)
    assert row["median_text"] == "30%"
    assert config.load(pages.api._config).player_ids == [ME, SECOND]
    session = pages.api.session(pages.session(5), {"2v2": "lobbies"})["usual"]
    assert next(r for r in session["rows"] if r["key"] == SUPERSONIC)["band_text"] == "30%"
    # A session before its first stats: by the PC's clock, the made-up one ended too long ago to wait for them
    monkeypatch.setattr(session_data, "STATS_FILL_S", 10 ** 9)
    for _ in range(2):
        pages.match({}, mine={})
    filling = pages.api.session(pages.session(2), {"2v2": "lobbies"})["usual"]
    assert filling["state"] == "filling"
    for where in (match["rank"], progress_page, session, filling):
        assert (where["lobbies"]["matches"], where["lobbies"]["players"]) == (75, 200)


def test_every_lobbies_read_of_a_page_gets_the_accounts_ticked_in_setup(pages, monkeypatch):
    """A page reads the lobbies in several places: for the button, to know whether the pick holds, and for the numbers.
    A place that drops the accounts can hide behind another one, so this test looks at each read."""
    pages.fiftieth()
    last, run, seen, read_lobbies = pages.ids[-1], pages.session(5), [], lobby_baseline.read

    def read(*args, player_ids=None, **kwargs):
        seen.append(set(player_ids or ()))
        return read_lobbies(*args, player_ids=player_ids, **kwargs)
    monkeypatch.setattr(lobby_baseline, "read", read)
    for pick in ("lobbies", None):
        for page, answer in {"match": lambda: pages.api.match(last, pick),
                             "all stats": lambda: pages.api.match_stats(last, pick),
                             "session": lambda: pages.api.session(run, {"2v2": pick} if pick else None),
                             "progress": lambda: pages.api.progress("2v2", "all", pick),
                             "chart": lambda: pages.api.progress_trend("2v2", "all", SUPERSONIC, pick)}.items():
            seen.clear()
            assert answer()["ok"], page
            assert seen or not pick, f"{page} reads the lobbies that the user picked"
            assert all(accounts == {ME, SECOND} for accounts in seen), (page, pick, seen)


def test_a_session_of_two_modes_leaves_the_account_ticked_in_setup_out_of_each(pages):
    """Five matches of 2v2, then two of 3v3, the second account in one match of each mode."""
    pages.match({SECOND: 99.0, "Epic:c1": 20.0, "Epic:c2": 20.0}, mine=25.0)
    pages.match({SECOND: 99.0, **{f"Epic:d{i}": 20.0 for i in range(4)}}, playlist=13)
    pages.match({f"Epic:e{i}": 20.0 for i in range(5)}, playlist=13)
    usual = pages.api.session(pages.session(7), {"2v2": "lobbies", "3v3": "lobbies"})["usual"]
    assert [(m["mode"], m["games"], m["lobbies"]["matches"], m["lobbies"]["players"]) for m in usual["modes"]] == [
        ("2v2", 5, 50, 149), ("3v3", 2, 2, 9)]
    assert usual["modes"][0]["band"]["key"] == "lobbies"


def test_the_pick_holds_neither_for_the_second_account_nor_in_a_new_data_folder(pages, tmp_path):
    """The pages keep asking for the lobbies that the user picked with the first account. The second account has 15
    matches and is in Diamond III; the new folder holds 49 matches with the same match numbers."""
    pages.fiftieth()
    assert pages.api.match(pages.ids[-1], "lobbies")["rank"]["used"] == "lobbies"
    db.insert_mmr(pages.con, 11, 900, "psynet", account_id=SECOND, tier=15, division=1)
    theirs = [pages.match({f"Epic:s{i}a": 10.0, f"Epic:s{i}b": 14.0}, me=SECOND, mine=20.0 + i) for i in range(15)]
    match, stats = pages.api.match(theirs[-1], "lobbies"), pages.api.match_stats(theirs[-1], "lobbies")
    session = stat_views.session_usual(pages.con, theirs[-3:], band="lobbies", player_ids=[ME, SECOND])
    for row in (match["rank"], session):
        assert (row["lobbies"]["numbers"], row["lobbies"]["matches"]) == (False, 15)
    assert match["rank"]["used"] == match["table"]["band"] == "diamond-3"
    assert stats["baseline_label"] == "Diamond III · 2v2 median"
    assert session["own_band"] == session["band"]["key"] == "diamond-3"
    assert pages.api.progress("2v2", "all", "lobbies")["band"] == "lobbies", "Progress shows the first account"
    (tmp_path / "new").mkdir()
    with app_over(tmp_path / "new") as new:
        assert new.ids == pages.ids[:49]
        rank = new.api.match(new.ids[-1], "lobbies")["rank"]
        assert (rank["lobbies"]["numbers"], rank["lobbies"]["matches"], rank["used"]) == (False, 49, "champion-1")
        assert new.api.match_stats(new.ids[-1], "lobbies")["baseline_label"] == "Champion I · 2v2 median"


def test_with_49_matches_each_page_keeps_the_own_rank(pages):
    gid = pages.ids[-1]
    page, stats = pages.api.match(gid, "lobbies"), pages.api.match_stats(gid, "lobbies")
    assert page["rank"]["lobbies"]["matches"] == 49 and page["rank"]["lobbies"]["numbers"] is False
    assert page["rank"]["used"] == page["table"]["band"] == "champion-1"
    assert stats["baseline"][SUPERSONIC] == pytest.approx(rank_median(SUPERSONIC), abs=1e-4)
    session = stat_views.session_usual(pages.con, pages.ids[-5:], band="lobbies")
    assert session["band"]["key"] == "champion-1" and session["lobbies"]["numbers"] is False
    asked = dict(now=NOW, band="lobbies", player_ids=[ME])
    page = progress.progress(pages.con, "2v2", "all", **asked)
    assert (page["band"], page["compare"]) == (None, "champion-1") and page["lobbies"]["matches"] == 49
    trend = progress.stat_trend(pages.con, "2v2", "all", SUPERSONIC, **asked)
    assert trend["bands"][0]["rank"] == "Champion I" and trend["better"] == "higher"
    assert stat_views.band_position(pages.con, "2v2", "all", **asked)["band_key"] == "champion-1"
