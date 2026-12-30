"""Tests of the stat views: session usual, band position, new highest."""
import json
import sqlite3

import pytest
from backpost import app, brand, db, stat_views
from backpost import app, db, matches, stat_views
from backpost import app, db, stat_views
from helpers_stat_views import NOW, at, band, game
from helpers_stat_views import at, game
from helpers_stat_views import HeldLoad, SeenWaits, in_thread


# --- band position (was test_band_position.py) ---
# The Progress page's "You and <band>": per shown stat the owner's mean over the page's playlist and
# range against the own band's middle half (p25 to p75 of backpost/site_baseline.json) and its median; the header's
# counts above, in and below the middle half; a stat without p25 or p75 is left out of the list and the count.
# kept stats only (stat_list.KEPT) the owner reader takes from 'site_aligned' rows: a count (boost stolen), two
# percents and a distance (m, one decimal); the neutral third has a median only
GOALS, SCORE, SAVES = "movement.percent_high_air", "boost.amount_stolen", "movement.percent_low_air"
SPEED, ASSISTS = "positioning.avg_distance_to_ball", "positioning.percent_neutral_third"
CELLS = {SCORE: {"median": 500, "p25": 400, "p75": 600}, GOALS: {"median": 10, "p25": 10, "p75": 20},
         SPEED: {"median": 1500, "p25": 1450, "p75": 1550}, SAVES: {"median": 2, "p25": 1, "p75": 3},
         ASSISTS: {"median": 1}}  # the neutral third: a median only, no middle half


@pytest.fixture
def con(tmp_path):
    c = db.connect(tmp_path / brand.DB_NAME)
    yield c
    c.close()


def _games(con, n=4, days_from=1.0, **values):
    base = {SCORE: 700, GOALS: 15, SPEED: 1400, SAVES: 2, ASSISTS: 1, **values}
    return [game(con, at(days=days_from + i), base, n=i) for i in range(n)]


def test_counts_and_places_of_each_stat(con, tmp_path, monkeypatch):
    band(tmp_path, monkeypatch, CELLS)
    _games(con)
    got = stat_views.band_position(con, "2v2", "all", now=NOW.astimezone())
    by = {s["key"]: s for s in got["stats"]}
    assert (got["state"], got["band"], got["mode"], got["games"]) == ("ready", "Champion", "2v2", 4)
    assert {k: s["place"] for k, s in by.items()} == {SCORE: "above", GOALS: "middle", SPEED: "below", SAVES: "middle"}
    assert (got["above"], got["middle"], got["below"], got["total"]) == (1, 2, 1, 4)
    assert ASSISTS not in by  # no p25 or p75: left out, and the "of N stats" count says 4
    goals = by[GOALS]
    assert (goals["mean_text"], goals["lo_text"], goals["median_text"], goals["hi_text"]) == ("15%", "10%", "10%", "20%")
    speed = by[SPEED]  # display units: uu x 0.01 = m
    assert (speed["mean"], speed["lo"], speed["hi"], speed["mean_text"]) == (14.0, 14.5, 15.5, "14.0 m")


def test_a_mean_on_a_band_end_is_in_the_middle_half(con, tmp_path, monkeypatch):
    # The place rule: "above" over p75, "below" under p25; a mean on an end itself is in the middle half
    band(tmp_path, monkeypatch, CELLS)
    _games(con, **{GOALS: 20, SAVES: 1})  # GOALS on its p75 (20), SAVES on its p25 (1)
    got = stat_views.band_position(con, "2v2", "all", now=NOW.astimezone())
    places = {s["key"]: s["place"] for s in got["stats"]}
    assert (places[GOALS], places[SAVES]) == ("middle", "middle")


def test_a_mean_outside_the_band_that_prints_as_its_end_takes_one_digit_more(con, tmp_path, monkeypatch):
    """The band-end tie: "14%" beside "14% to 17%" under "below the middle half" read as a
    contradiction. A mean outside the band that prints as an end makes the mean and both ends take one digit more
    (up to three) until they differ (the rule of Progress.tsx bandInfo); inside the band or apart, nothing changes."""
    band(tmp_path, monkeypatch, {GOALS: {"median": 15, "p25": 14, "p75": 17}})
    game(con, at(days=1), {GOALS: 13.8}, n=1)
    game(con, at(days=2), {GOALS: 13.8}, n=2)
    row = next(s for s in stat_views.band_position(con, "2v2", "all", now=NOW.astimezone())["stats"] if s["key"] == GOALS)
    assert row["place"] == "below"
    assert (row["mean_text"], row["lo_text"], row["hi_text"], row["median_text"]) == ("13.8%", "14.0%", "17.0%", "15%")
    # the rule alone: a deeper tie takes more digits; inside the band or printed apart, the texts stay
    assert stat_views.band_end_texts(GOALS, 3.996, 4.0, 7.0, "below", 0, 0) == ("3.996%", "4.000%", "7.000%")
    assert stat_views.band_end_texts(GOALS, 4.2, 4.0, 7.0, "middle", 0, 0) == ("4%", "4%", "7%")
    assert stat_views.band_end_texts(GOALS, 2.0, 4.0, 7.0, "below", 0, 0) == ("2%", "4%", "7%")
    assert stat_views.band_end_texts(GOALS, 7.3, 4.0, 7.0, "above", 0, 0) == ("7.3%", "4.0%", "7.0%")


def test_the_lead_stats_come_first_in_their_order(con, tmp_path, monkeypatch):
    band(tmp_path, monkeypatch, CELLS)
    _games(con)
    keys = [s["key"] for s in stat_views.band_position(con, "2v2", "all", now=NOW.astimezone())["stats"]]
    assert keys == [GOALS, SAVES, SCORE, SPEED]  # BAND_LEAD = stat_list.KEPT in SSL order


def test_the_mean_is_over_the_page_range(con, tmp_path, monkeypatch):
    band(tmp_path, monkeypatch, CELLS)
    _games(con, n=3, days_from=40, **{SCORE: 100})   # older than 30 days: below the middle half
    _games(con, n=3, days_from=1, **{SCORE: 500})
    month = stat_views.band_position(con, "2v2", "30d", now=NOW.astimezone())
    every = stat_views.band_position(con, "2v2", "all", now=NOW.astimezone())
    score = lambda got: next(s for s in got["stats"] if s["key"] == SCORE)
    assert (month["games"], score(month)["mean"], score(month)["place"]) == (3, 500, "middle")
    assert (every["games"], score(every)["mean"], score(every)["place"]) == (6, 300, "below")


def test_empty_states(con, tmp_path, monkeypatch):
    band(tmp_path, monkeypatch, CELLS)
    _games(con, n=3, days_from=40)
    none = stat_views.band_position(con, "2v2", "30d", now=NOW.astimezone())
    assert (none["state"], none["stats"], none["total"]) == ("none", [], 0)
    other = stat_views.band_position(con, "3v3", "all", now=NOW.astimezone())  # the file holds no 3v3 cell
    assert (other["state"], other["band"]) == ("no_band", None)


def test_the_progress_answer_carries_the_block(con, tmp_path, monkeypatch):
    band(tmp_path, monkeypatch, CELLS)
    _games(con, n=6)
    api = app.Api(None, tmp_path / "reports")
    got = api.progress("2v2", "all")
    assert got["band_position"]["state"] == "ready" and got["band_position"]["total"] == 4
    assert got["band_position"]["words"]["band_title"] == "You and {band}"


# --- new highest (was test_records.py) ---
# "New highest", the lead stats a game set (the Session line and Home's latest card). The Progress page's
# "Your highest" block left; the feat and minimum rules stay with New highest.
GOALS_records, SHOTS, PCT, SAVES_records = "core.goals", "core.shots", "core.shooting_percentage", "core.saves"
SUBTR = "subtr"
# New highest names kept stats only (LEAD_KEYS = stat_list.KEPT) whose larger value is a feat (feat_keys: the
# shipped directions block grades supersonic and boost stolen "higher", the distance to the ball flat); all three are
# read from 'site_aligned' rows
SONIC, STOLEN, DIST = "movement.percent_supersonic_speed", "boost.amount_stolen", "positioning.avg_distance_to_ball"


def _history(con, n=12, playlist=11, days_from=5.0):
    """n games, one a day: supersonic 20 %, boost stolen 300 and a distance to the ball of 2000, 2100 or 2200."""
    return [game(con, at(days=days_from + i), {SONIC: 20, STOLEN: 300, DIST: 2000 + 100 * (i % 3)},
                 playlist=playlist, n=i) for i in range(n)]


def test_the_band_block_keeps_the_kept_stats_and_sends_the_tile_name(con, tmp_path, monkeypatch):
    """A goal against as the last defender, a demolition taken, boost lost to overfill hold no
    "highest" (feat_keys). The band block keeps the kept stats only (stat_list.KEPT): the other stats, which come
    along with a match that holds no kept stat, are not listed; it sends the tile name (stat_list.short_name) beside
    the full name, as the Progress cards show."""
    # the parser's rows (source subtr) of goals, demolitions taken, overfill and goals against as the last defender;
    # the site's supersonic share
    stored = {"core.goals": 2, "demo.demos_taken": 3, "boost.overfill_total": 900, "core.goals_against_while_most_back": 4}
    for i in range(3):
        game(con, at(days=2 + i), stored, n=i, source=SUBTR)
        game(con, at(days=2 + i, hours=1), {"movement.percent_supersonic_speed": 14}, n=10 + i)
    keys = ("core.goals", "demo.taken", "boost.amount_overfill", "positioning.goals_against_while_last_defender",
            "movement.percent_supersonic_speed")
    held_all = {k for g in stat_views.owner_games(con) for k in g["values"]}
    assert set(keys) <= held_all, sorted(held_all)  # these matches hold no kept stat, or that one alone
    assert not stat_views.feat_keys() & {"demo.taken", "boost.amount_overfill", "positioning.goals_against_while_last_defender"}
    cells = {k: {"median": 1, "p25": 0.5, "p75": 2} for k in keys}
    band(tmp_path, monkeypatch, cells)
    block = stat_views.band_position(con, "2v2", "all", now=NOW.astimezone())
    by = {s["key"]: s for s in block["stats"]}
    assert set(by) == {"movement.percent_supersonic_speed"}, sorted(by)
    assert (by["movement.percent_supersonic_speed"]["short"], by["movement.percent_supersonic_speed"]["label"]) == (
        "Supersonic", "Percent at supersonic speed")
    # The band block's no-numbers words
    assert block["words"]["band_no_band"] == "No {mode} numbers for your rank yet."


def test_the_shipped_band_files_directions_decide(con, tmp_path, monkeypatch):
    """the directions block of the shipped band file (tools/band_baseline.py) decides; FEAT_FALLBACK
    holds only while the file has none. A block that grades demolitions higher and bcpm flat moves both."""
    path = band(tmp_path, monkeypatch, {GOALS_records: {"median": 1, "p25": 0, "p75": 2}})
    data = json.loads(path.read_text("utf-8"))
    data["directions"] = {GOALS_records: {"direction": "higher", "source": "fixed", "playlists": {}},
                          "demo.inflicted": {"direction": "higher", "source": "trend", "playlists": {}},
                          "boost.bcpm": {"direction": "flat", "source": "trend", "playlists": {}}}
    path.write_text(json.dumps(data), encoding="utf-8")
    game(con, at(days=2), {GOALS_records: 1, "demo.demos_inflicted": 3}, n=1, source=SUBTR)
    game(con, at(days=1), {"bcpm": 400}, n=2, source="replay")
    assert {"demo.inflicted", "boost.bcpm"} <= {k for g in stat_views.owner_games(con) for k in g["values"]}
    assert stat_views.feat_keys() == {GOALS_records, "demo.inflicted"}


def test_a_flat_or_lower_stat_holds_no_new_highest(con):
    """the distance to the ball (flat from GC to SSL) holds no "New highest", and a cut stat (goals) none
    either, while the game's supersonic share and boost stolen still do."""
    for i in range(10):
        game(con, at(days=20 - i), {SONIC: 20, STOLEN: 300, DIST: 2000, GOALS_records: 1}, n=i)
    big = game(con, at(days=1), {SONIC: 40, STOLEN: 900, DIST: 9000, GOALS_records: 4}, n=30)
    held_all = {k for g in stat_views.owner_games(con) for k in g["values"]}
    assert DIST in held_all, sorted(held_all)  # read, then left out on purpose
    assert [n["key"] for n in stat_views.new_highest(con, [big])] == [SONIC, STOLEN]


def test_new_highest_reads_the_same_minimum(con, monkeypatch):
    # a ratio of counted events holds a highest only from a game whose denominator reaches stat_views.RATIO_MIN
    monkeypatch.setattr(stat_views, "LEAD_KEYS", (PCT,))
    for i in range(10):
        game(con, at(days=20 - i), {GOALS_records: 1, SHOTS: 5}, n=i, source=SUBTR)
    one = game(con, at(days=2), {GOALS_records: 1, SHOTS: 1}, n=20, source=SUBTR)
    five = game(con, at(days=1), {GOALS_records: 3, SHOTS: 5}, n=21, source=SUBTR)
    assert stat_views.new_highest(con, [one]) == []
    assert [(n["label"], n["text"]) for n in stat_views.new_highest(con, [five])] == [("Shooting percentage", "60%")]


def test_abandoned_games_count_nowhere(con, monkeypatch):
    _history(con)
    big = game(con, at(days=1), {SONIC: 90, STOLEN: 900}, n=90)
    assert stat_views.new_highest(con, [big])  # a highest while not abandoned
    monkeypatch.setattr(matches, "abandoned_ids", lambda con: {big})
    con.execute("UPDATE games SET won = won WHERE id = ?", (big,))  # a new database state: the views read again
    con.commit()
    stat_views._CACHE.clear()
    assert stat_views.new_highest(con, [big]) == [] and len(stat_views.owner_games(con)) == 12


def test_new_highest_needs_ten_earlier_games_and_a_standing_highest(con):
    first = _history(con, n=1, days_from=30)[0]
    assert stat_views.new_highest(con, [first]) == []  # one game sets everything: no record
    _history(con, n=10, days_from=10)
    big = game(con, at(days=1), {SONIC: 40, STOLEN: 800, DIST: 2000}, n=91)
    assert [(n["label"], n["text"]) for n in stat_views.new_highest(con, [big])] == [
        ("Percent at supersonic speed", "40%"), ("Boost stolen per 5 min", "800")]
    later = game(con, at(hours=1), {SONIC: 50, STOLEN: 500}, n=92)
    assert [n["label"] for n in stat_views.new_highest(con, [big])] == ["Boost stolen per 5 min"]  # supersonic 40 no longer stands
    assert [n["label"] for n in stat_views.new_highest(con, [later])] == ["Percent at supersonic speed"]


def test_1v1_keeps_its_own_new_highest_pool(con):
    """1v1 (playlist 10) holds its own record pool; 2v2 and 3v3 keep
    their one shared pool as before. A 1v1 boost stolen 900 is no bar for a 2v2 game: the 2v2 game with 600, the best
    2v2 value, gets its New highest; a later 1v1 game above 900 gets one in the 1v1 pool."""
    for i in range(12):
        game(con, at(days=40 - i), {STOLEN: 300}, playlist=11, n=i)  # 2v2 history
    for i in range(10):
        game(con, at(days=25 - i), {STOLEN: 300}, playlist=10, n=100 + i)  # 1v1 history
    solo = game(con, at(days=10), {STOLEN: 900}, playlist=10, n=200)
    duo = game(con, at(days=5), {STOLEN: 600}, playlist=11, n=201)
    assert [(n["label"], n["text"]) for n in stat_views.new_highest(con, [solo])] == [("Boost stolen per 5 min", "900")]
    assert [(n["label"], n["text"]) for n in stat_views.new_highest(con, [duo])] == [("Boost stolen per 5 min", "600")]
    solo_more = game(con, at(days=2), {STOLEN: 950}, playlist=10, n=202)
    assert [n["text"] for n in stat_views.new_highest(con, [solo_more])] == ["950"]
    assert [n["text"] for n in stat_views.new_highest(con, [duo])] == ["600"]  # the 1v1 950 does not take it
    assert stat_views.new_highest(con, [solo]) == []  # 950 now stands in 1v1
    # a session of both pools: one item per pool for the key, the team pool first (the UI keys the items by key)
    both = stat_views.new_highest(con, [solo_more, duo])
    assert [(n["key"], n["text"], n["game_id"]) for n in both] == [(STOLEN, "600", duo), (STOLEN, "950", solo_more)]
    # 2v2 and 3v3 still share one pool: a 3v3 game above 600 takes the 2v2 game's highest
    trio = game(con, at(days=1), {STOLEN: 700}, playlist=13, n=203)
    assert [n["text"] for n in stat_views.new_highest(con, [trio])] == ["700"]
    assert stat_views.new_highest(con, [duo]) == []


def test_home_card_carries_the_new_highest_and_progress_no_records(con, tmp_path):
    _history(con)
    big = game(con, at(hours=1), {SONIC: 40, STOLEN: 500}, n=93)
    api = app.Api(None, tmp_path / "reports")
    card = api._latest_card(big)
    assert card["records_new"]["label"] == "New highest"
    assert [(n["label"], n["text"]) for n in card["records_new"]["items"]] == [
        ("Percent at supersonic speed", "40%"), ("Boost stolen per 5 min", "500")]
    page = api.progress("2v2", "all")
    assert "records" not in page and "moving" in page  # the two trend lists in place of Your highest


# --- session usual (was test_session_usual.py) ---
# The Session page's "This session and your usual": the session's stats furthest from the owner's
# usual (mean and one standard deviation over the last 20 same-playlist games before the session), the dots of
# tonight's games, the empty state below 10 usual games, and the "New highest" line (backpost/stat_views.py).
# kept stats (stat_list.KEPT) of 'site_aligned' rows: the distance to the ball (m), the neutral third and high in
# the air (%) and boost stolen; the average speed in % of supersonic is a cut stat the card never lists
SPEED_session_usual, SPEED_PCT = "positioning.avg_distance_to_mates", "movement.avg_speed_percentage"
BEHIND, GOALS_session_usual, SCORE_session_usual = ("positioning.percent_neutral_third", "movement.percent_high_air",
                                                    "boost.amount_stolen")


def _usual(con, n: int, days_from: float = 1.0, playlist: int = 11) -> None:
    """n usual games, one a day before the session: distance to the ball 1400 or 1500 uu (mean 1450), the neutral
    third 50 or 52 %, high in the air 1 %, boost stolen 400."""
    for i in range(n):
        game(con, at(days=days_from + i), {SPEED_session_usual: 1400 + 100 * (i % 2), SPEED_PCT: 60 + 2 * (i % 2),
                                           BEHIND: 50 + 2 * (i % 2), GOALS_session_usual: 1, SCORE_session_usual: 400}, playlist=playlist, n=i)


def _tonight(con) -> list[int]:
    return [game(con, at(hours=2), {SPEED_session_usual: 1600, SPEED_PCT: 64, BEHIND: 51, GOALS_session_usual: 1, SCORE_session_usual: 410}, won=True, n=1),
            game(con, at(hours=1), {SPEED_session_usual: 1650, SPEED_PCT: 64, BEHIND: 52, GOALS_session_usual: 2, SCORE_session_usual: 420}, won=False, n=2)]


def test_rows_order_by_the_gap_in_usual_spreads_with_tonight_usual_and_change(con):
    _usual(con, 12)
    ids = _tonight(con)
    got = stat_views.session_usual(con, ids)
    assert (got["state"], got["mode"], got["n"], got["games"]) == ("ready", "2v2", 12, 2)
    first = got["rows"][0]
    # distance: tonight 1625 uu = 16.25 m (shown 16.3) against a usual 1450 = 14.5 m, the largest gap in spreads
    assert (first["key"], first["label"], first["tonight_text"], first["usual_text"], first["change_text"]) == (
        SPEED_session_usual, "Average distance to team-mates", "16.3 m", "14.5 m",
        "+1.8 m")  # no-break spaces
    assert first["lo"] < 14.5 < first["hi"] and first["z"] == pytest.approx(175 / 52.2, abs=0.01)
    # one dot per game tonight, in display units, with its result
    assert [(d["value"], d["won"], d["game_id"]) for d in first["dots"]] == [(16.0, True, ids[0]), (16.5, False, ids[1])]
    zs = [r["z"] for r in got["rows"]]
    assert zs == sorted(zs, reverse=True) and len(got["rows"]) <= stat_views.USUAL_ROWS
    # a cut stat (the speed in % of supersonic) and a stat with no usual spread (score) are never rows
    assert SPEED_PCT not in [r["key"] for r in got["rows"]]
    assert SCORE_session_usual not in [r["key"] for r in got["rows"]]


def test_fewer_than_ten_usual_games_give_the_empty_state(con):
    _usual(con, 9)
    got = stat_views.session_usual(con, _tonight(con))
    assert (got["state"], got["n"], got["need"], got["rows"]) == ("thin", 9, 10, [])
    assert got["words"]["usual_thin"].format(need=got["need"], mode=got["mode"], n=got["n"]) == (
        "Your usual needs 10 2v2 matches before this session. You have 9.")  # no 30-day window


def test_ten_usual_games_are_enough_for_the_card(con):
    # The minimum is ten usual games (stat_views.USUAL_MIN): the tenth game ends the empty state
    _usual(con, 10)
    got = stat_views.session_usual(con, _tonight(con))
    assert (got["state"], got["n"]) == ("ready", 10) and got["rows"]


def test_the_usual_is_the_last_20_games_of_the_playlist_and_the_legend_says_so(con):
    # One window, your last 20 games, as the card's highlights.OWN_GAMES)
    from backpost import highlights
    assert stat_views.USUAL_LAST == highlights.OWN_GAMES == 20
    _usual(con, 4)                       # days 1 to 4
    _usual(con, 30, days_from=40)        # days 40 to 69: 16 of them are among the last 20
    _usual(con, 6, playlist=13)          # another playlist: never in it
    got = stat_views.session_usual(con, _tonight(con))
    assert (got["state"], got["n"]) == ("ready", 20)
    legend = got["words"]["usual_legend"].format(n=got["n"], mode=got["mode"], games=2, games_word="games", won=1, lost=1)
    assert legend == ("Usual: your average per match in your last 20 2v2 matches before this session. This session: 2 2v2 "
                      "games with replays, 1 won, 1 lost.")
    assert not any("30 days" in str(text) for text in got["words"].values())
    assert got["rows"] and got["rows"][0]["key"] == SPEED_session_usual


def test_only_the_newest_20_games_count(con):
    for i in range(25):                  # older games, far faster: they must not reach the usual
        game(con, at(days=100 + i), {SPEED_session_usual: 2200, SPEED_PCT: 90, BEHIND: 40, GOALS_session_usual: 3,
                                     SCORE_session_usual: 900}, n=100 + i)
    _usual(con, 20)
    got = stat_views.session_usual(con, _tonight(con))
    assert got["n"] == 20
    speed = next(r for r in got["rows"] if r["key"] == SPEED_session_usual)
    assert speed["usual_text"] == "14.5 m"  # 1450 uu: the 20 newest only


def test_a_session_without_stat_rows_has_no_card(con):
    _usual(con, 12)
    bare = game(con, at(hours=1), {}, n=9)
    assert stat_views.session_usual(con, [bare]) is None
    assert stat_views.session_usual(con, []) is None


def test_a_new_highest_of_the_session_is_listed(con):
    _usual(con, 12)
    ids = _tonight(con)
    big = game(con, at(hours=0.5), {SPEED_session_usual: 1500, BEHIND: 51, GOALS_session_usual: 6, SCORE_session_usual: 1123}, won=False, score=(6, 7), n=3)
    got = stat_views.session_usual(con, ids + [big])
    # high in the air is no feat in the shipped directions block, and the distance a flat one: only boost
    # stolen sets a new highest
    assert [(n["label"], n["text"], n["game_id"]) for n in got["new"]] == [("Boost stolen per 5 min", "1,123", big)]


def test_session_detail_carries_the_card(con, monkeypatch):
    _usual(con, 12)
    ids = _tonight(con)
    games = [{"id": i} for i in ids]
    assert app._session_usual(con, games, set())["state"] == "ready"
    assert app._session_usual(con, games, set(ids)) is None  # abandoned games count nowhere

    def boom(*_):
        raise RuntimeError("read failed")
    monkeypatch.setattr(stat_views, "session_usual", boom)
    assert app._session_usual(con, games, set()) is None  # a failed read costs only the card


def test_session_usual_list_a_three_sorts_ssl_column_same_rule_and_1v1(con, tmp_path, monkeypatch):
    """List A (first 10 of KEPT), three sort keys (rank, toward, away), Same < 0.25 sd, SSL Higher/Lower, and 1v1."""
    from backpost import rank_benchmarks, stat_list
    monkeypatch.setattr(rank_benchmarks, "current_rank", lambda c, pl, player_id=None: (1300, 18, 1))
    k_toward = "movement.percent_high_air"       # in KEPT[:10]; SSL higher than usual, session moves UP -> toward
    k_away = "movement.percent_supersonic_speed"  # in KEPT[:10]; SSL higher than usual, session moves DOWN -> away
    k_same = "movement.percent_low_air"           # in KEPT[:10]; change < 0.25 sd -> same
    k_cut = "positioning.avg_distance_to_ball"    # outside KEPT[:10] -> excluded from session_usual
    gc = {k_toward: {"median": 12.0, "p25": 10.0, "p75": 14.0, "n": 200},
          k_away: {"median": 18.0, "p25": 16.0, "p75": 20.0, "n": 200},
          k_same: {"median": 30.0, "p25": 25.0, "p75": 35.0, "n": 200}}
    ssl = {k_toward: {"median": 15.0, "p25": 13.0, "p75": 17.0, "n": 200},
           k_away: {"median": 22.0, "p25": 20.0, "p75": 24.0, "n": 200},
           k_same: {"median": 35.0, "p25": 30.0, "p75": 40.0, "n": 200}}
    path = tmp_path / "site_baseline.json"
    path.write_text(json.dumps({"playlists": {"11": {"grand-champion": {"n_replays": 200, "stats": gc},
                                                     "ssl": {"n_replays": 200, "stats": ssl}}}}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    stat_list._BASELINE_CACHE.clear()
    for i in range(12):
        game(con, at(days=2 + i), {k_toward: 6.0 + 2.0 * (i % 2), k_away: 14.0 + 2.0 * (i % 2),
                                   k_same: 24.0 + 4.0 * (i % 2), k_cut: 1500.0 + 100.0 * (i % 2)}, n=i)
    ids = [game(con, at(hours=2), {k_toward: 16.0, k_away: 10.0, k_same: 26.2, k_cut: 2000.0}, won=True, n=50),
           game(con, at(hours=1), {k_toward: 16.0, k_away: 10.0, k_same: 26.2, k_cut: 2000.0}, won=False, n=51)]
    by_rank = stat_views.session_usual(con, ids, band="grand-champion", sort="rank")
    by_toward = stat_views.session_usual(con, ids, band="grand-champion", sort="toward")
    by_away = stat_views.session_usual(con, ids, band="grand-champion", sort="away")
    assert k_cut not in {r["key"] for r in by_rank["rows"]}
    assert by_rank["rows"][0]["key"] == k_away  # gap |10 - 18| / 4 = 2.0 > |16 - 12| / 4 = 1.0
    assert by_toward["rows"][0]["key"] == k_toward and by_away["rows"][0]["key"] == k_away
    rows = {r["key"]: r for r in by_rank["rows"]}
    assert (rows[k_toward]["change_side"], rows[k_toward]["ssl_word"], rows[k_toward]["ssl_text"]) == (
        "toward", "Higher", "15%")
    assert (rows[k_away]["change_side"], rows[k_away]["ssl_word"]) == ("away", "Lower")
    assert rows[k_same]["change_side"] == "same"  # |26.2 - 26.0| = 0.2 < 0.25 * ~2.09
    # 1v1 (playlist 10): Usual and Change only, no rank columns, change without side
    for i in range(12):
        game(con, at(days=2 + i, hours=2), {k_toward: 6.0 + 2.0 * (i % 2)}, playlist=10, n=200 + i)
    solo_ids = [game(con, at(hours=1), {k_toward: 14.0}, playlist=10, n=250)]
    solo = stat_views.session_usual(con, solo_ids)
    assert solo["band"] is None and solo["sorts"] == []
    r0 = solo["rows"][0]
    assert (r0["band_value"], r0["ssl_value"], r0["ssl_word"], r0["change_side"], r0["side"]) == (
        None, None, None, None, None)


def test_session_usual_change_that_rounds_to_zero_reads_same(con, tmp_path, monkeypatch):
    """A session mean that moved more than the same rule allows but shows the usual's number (11% vs 11%) is "same",
    not "away" with a change of 0."""
    from backpost import stat_list
    key = "movement.percent_supersonic_speed"
    ssl = {key: {"median": 22.0, "p25": 20.0, "p75": 24.0, "n": 200}}
    path = tmp_path / "site_baseline.json"
    path.write_text(json.dumps({"playlists": {"11": {"ssl": {"n_replays": 200, "stats": ssl}}}}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    stat_list._BASELINE_CACHE.clear()
    for i in range(12):
        game(con, at(days=2 + i), {key: 10.8 + 0.4 * (i % 2)}, n=i)
    ids = [game(con, at(hours=1), {key: 10.6}, n=50)]  # |10.6 - 11.0| = 0.4 > 0.25 * ~0.21, both show 11
    row = {r["key"]: r for r in stat_views.session_usual(con, ids)["rows"]}[key]
    assert (row["tonight_text"], row["usual_text"], row["change"], row["change_side"]) == ("11%", "11%", 0, "same")


def test_session_usual_1v1_zero_non_1v1_without_ssl_and_small_swing(con, tmp_path, monkeypatch):
    """1v1 zero change sends change=0 with change_side=None (no SSL); a non-1v1 playlist without SSL data keeps
    ssl_text and change_side None; a small swing whose shown numbers differ (0.12 s vs 0.13 s) keeps its signed
    change with change_side='same'."""
    from backpost import stat_list
    k_zero = "movement.percent_supersonic_speed"
    k_slide = "movement.avg_powerslide_duration"
    # (a) 1v1 zero change: change=0 (UI draws "same"), change_side=None, ssl_text=None
    for i in range(12):
        game(con, at(days=20 + i), {k_zero: 10.8 + 0.4 * (i % 2)}, playlist=10, n=300 + i)
    solo_ids = [game(con, at(days=19), {k_zero: 10.6}, playlist=10, n=350)]
    solo = stat_views.session_usual(con, solo_ids)
    r_solo = {r["key"]: r for r in solo["rows"]}[k_zero]
    assert (r_solo["tonight_text"], r_solo["usual_text"], r_solo["change"]) == ("11%", "11%", 0)
    assert (r_solo["change_side"], r_solo["ssl_text"]) == (None, None)
    # (b) non-1v1 (2v2) without SSL data: no band, no ssl_text, change_side=None -> no blank SSL column
    empty_path = tmp_path / "empty_baseline.json"
    empty_path.write_text(json.dumps({"playlists": {}}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", empty_path)
    stat_list._BASELINE_CACHE.clear()
    for i in range(12):
        game(con, at(days=2 + i), {k_zero: 10.8 + 0.4 * (i % 2)}, n=400 + i)
    team_ids = [game(con, at(hours=1), {k_zero: 10.6}, n=450)]
    no_ssl = stat_views.session_usual(con, team_ids)
    assert no_ssl["band"] is None and no_ssl["sorts"] == []
    by_no_ssl = {r["key"]: r for r in no_ssl["rows"]}
    assert all(r["ssl_text"] is None and r["change_side"] is None for r in by_no_ssl.values())
    assert by_no_ssl[k_zero]["change"] == 0
    # (c) 2v2 with SSL: 0.12 s vs 0.13 s within 0.25 SD -> signed change -0.01 s with change_side="same"
    for i in range(12):
        game(con, at(days=2 + i, hours=1),
             {"powerslide.total_duration": (0.09 + 0.08 * (i % 2)) * 20, "powerslide.press_count": 20},
             n=500 + i, source=SUBTR)
    slide_ids = [game(con, at(hours=2), {"powerslide.total_duration": 0.12 * 20, "powerslide.press_count": 20},
                      n=550, source=SUBTR)]
    ssl_path = tmp_path / "ssl_baseline.json"
    ssl_path.write_text(json.dumps({"playlists": {"11": {"ssl": {"n_replays": 200, "stats": {
        k_zero: {"median": 22.0, "p25": 20.0, "p75": 24.0, "n": 200},
        k_slide: {"median": 0.11, "p25": 0.10, "p75": 0.12, "n": 200},
    }}}}}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", ssl_path)
    stat_list._BASELINE_CACHE.clear()
    with_ssl = {r["key"]: r for r in stat_views.session_usual(con, slide_ids)["rows"]}
    r_slide = with_ssl[k_slide]
    assert (r_slide["tonight_text"], r_slide["usual_text"], r_slide["change"], r_slide["change_text"]) == (
        "0.12\xa0s", "0.13\xa0s", -0.01, "\u22120.01\xa0s")
    assert r_slide["change_side"] == "same"
    # (d) team zero -> change=0, change_side="same"
    team_zero = {r["key"]: r for r in stat_views.session_usual(con, team_ids)["rows"]}[k_zero]
    assert (team_zero["change"], team_zero["change_side"]) == (0, "same")


def test_session_games_per_game_table_with_results_sides_mean_and_usual(con, tmp_path, monkeypatch):
    """session_games returns per-game results, all 13 kept stat rows, cell values/sides vs usual, mean and usual."""
    from backpost import stat_list
    k1, k2, k3 = "movement.percent_high_air", "positioning.avg_distance_to_ball", "movement.percent_supersonic_speed"
    ssl = {k: {"median": 20.0, "p25": 15.0, "p75": 25.0, "n": 200} for k in stat_list.KEPT}
    path = tmp_path / "site_baseline.json"
    path.write_text(json.dumps({"playlists": {"11": {"ssl": {"n_replays": 200, "stats": ssl}}}}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    stat_list._BASELINE_CACHE.clear()
    for i in range(12):
        game(con, at(days=2 + i), {k1: 8.0 + 2.0 * (i % 2), k2: 1400.0 + 100.0 * (i % 2),
                                   k3: 10.8 + 0.4 * (i % 2)}, n=i)
    g1 = game(con, at(hours=2), {k1: 15.0, k2: 1450.0, k3: 10.6}, won=True, score=(3, 1), n=80)
    g2 = game(con, at(hours=1), {k1: 4.0, k2: 1450.0, k3: 5.0}, won=False, score=(1, 2), n=81)
    got = stat_views.session_games(con, [g1, g2])
    assert got["ok"] and got["mode"] == "2v2" and len(got["rows"]) == 13
    assert [(g["game_id"], g["result"], g["own"], g["opp"]) for g in got["games"]] == [
        (g1, "Win", 3, 1), (g2, "Loss", 1, 2)]
    r1 = next(r for r in got["rows"] if r["key"] == k1)
    assert r1["usual"] == 9 and r1["mean"] == 9.5
    assert [(c["game_id"], c["side"]) for c in r1["cells"]] == [(g1, "toward"), (g2, "away")]
    # 10.6 against a usual of 11.0 moved past the same rule but the cell shows 11%, the usual's number: "same"
    r3 = next(r for r in got["rows"] if r["key"] == k3)
    assert [(c["text"], c["side"]) for c in r3["cells"]] == [("11%", "same"), ("5%", "away")]


def test_band_position_last10_mean_gap_and_ssl_word(con, tmp_path, monkeypatch):
    """You and <rank> uses the player's last-10 mean and carries gap, SSL number, and Higher/Lower."""
    from backpost import stat_list
    key = "movement.percent_high_air"
    path = tmp_path / "site_baseline.json"
    path.write_text(json.dumps({"playlists": {"11": {
        "champion": {"n_replays": 200, "stats": {key: {"median": 10.0, "p25": 8.0, "p75": 12.0, "n": 200}}},
        "ssl": {"n_replays": 200, "stats": {key: {"median": 15.0, "p25": 13.0, "p75": 17.0, "n": 200}}},
    }}}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    stat_list._BASELINE_CACHE.clear()
    # 5 older games at 2%, then 10 recent games at 18%: last-10 mean must be 18%, above SSL 15% ("Higher")
    for i in range(15):
        game(con, at(days=20 - i), {key: 2.0 if i < 5 else 18.0}, n=i)
    got = stat_views.band_position(con, "2v2", "all", now=NOW.astimezone())
    row = next(s for s in got["stats"] if s["key"] == key)
    assert row["mean"] == 18.0 and row["gap"] == 8.0 and row["gap_text"] == "+8"
    assert (row["ssl"], row["ssl_text"], row["ssl_word"]) == (15.0, "15%", "Higher")


def test_short_game_stays_out_of_owner_games_band_position_and_stamp_tracks_duration(tmp_path, monkeypatch):
    """A 105 s read game is left out of owner_games, band_position (peer comparison), session_usual, session_games
    and new_highest; changing games.duration_s invalidates the owner_games cache."""
    from backpost import db, stat_list, stats_store
    from helpers_stat_views import ME
    key = "movement.percent_high_air"
    path = tmp_path / "site_baseline.json"
    path.write_text(json.dumps({"playlists": {"11": {
        "champion": {"n_replays": 200, "stats": {key: {"median": 10.0, "p25": 8.0, "p75": 12.0, "n": 200}}},
        "ssl": {"n_replays": 200, "stats": {key: {"median": 15.0, "p25": 13.0, "p75": 17.0, "n": 200}}},
    }}}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    stat_list._BASELINE_CACHE.clear()
    con = db.connect(tmp_path / "backpost.db")
    try:
        for i in range(12):
            game(con, at(days=20 - i), {key: 10.0 + (i % 2) * 2.0}, n=i)
        full = game(con, at(hours=2), {key: 14.0}, n=40)
        stamp = at(hours=1).strftime("%Y-%m-%d %H-%M-%S")
        short = db.insert_game(con, dict(path="short.replay", player_id=ME, played_at=stamp, playlist_id=11,
                                         team_size=2, duration_s=105.0, won=0, own_score=0, opp_score=3,
                                         active_seconds=100.0, match_guid="SHORT001", game_key="SHORT001"))
        stats_store.write_stats(con, "SHORT001", [{"player": ME, "key": key, "value": 95.0, "is_owner": True}],
                                "site_aligned", "t", played_at=stamp)
        con.commit()
        assert short not in {g["game_id"] for g in stat_views.owner_games(con)}
        bp = stat_views.band_position(con, "2v2", "all", now=NOW.astimezone())
        row = next(s for s in bp["stats"] if s["key"] == key)
        assert bp["games"] == 13 and row["mean"] < 12.0, (bp["games"], row)
        assert stat_views.session_usual(con, [full, short])["games"] == 1
        assert [g["game_id"] for g in stat_views.session_games(con, [full, short])["games"]] == [full]
        assert stat_views.new_highest(con, [short]) == []
        # Updating duration_s to a full game invalidates _stamp so owner_games immediately includes it
        con.execute("UPDATE games SET duration_s = 300.0 WHERE id = ?", (short,))
        con.commit()
        assert short in {g["game_id"] for g in stat_views.owner_games(con)}
    finally:
        con.close()


def test_band_position_peers_precision_matches_chart_and_zero_gap_reads_same(con, tmp_path, monkeypatch):
    """Peers rows share the chart/Trends precision (report_fmt.shown_number with mean=True: 1 decimal under 10 for
    whole-number stats including percents) and every gap that rounds to zero at shown precision reads 'same'."""
    from backpost import report_fmt, stat_list
    pct = "movement.percent_high_air"          # %, precision 0, values < 10 -> 1 decimal
    pct_hi = "movement.percent_low_air"        # %, precision 0, values >= 10 -> 0 decimals, zero gap
    dist = "positioning.avg_distance_to_ball"  # m, precision 1, scale 0.01, zero gap (was "0.0 m")
    cnt = "boost.count_stolen_small"           # count, precision 0, values < 10 -> 1 decimal
    dur = "movement.avg_powerslide_duration"   # s, precision 2, zero gap (was "0.00 s")
    nb, minus = report_fmt.NBSP, report_fmt.MINUS
    champ = {
        pct: {"median": 5.5, "p25": 4.2, "p75": 7.1, "n": 200},
        pct_hi: {"median": 37.65, "p25": 34.69, "p75": 40.62, "n": 200},
        dist: {"median": 2421.0, "p25": 2252.0, "p75": 2605.0, "n": 200},
        cnt: {"median": 7.8, "p25": 5.0, "p75": 9.2, "n": 200},
        dur: {"median": 0.124, "p25": 0.10, "p75": 0.14, "n": 200},
    }
    ssl = {
        pct: {"median": 9.4, "p25": 7.0, "p75": 11.0, "n": 200},
        pct_hi: {"median": 40.97, "p25": 38.0, "p75": 43.0, "n": 200},
        dist: {"median": 2293.0, "p25": 2100.0, "p75": 2400.0, "n": 200},
        cnt: {"median": 9.5, "p25": 8.0, "p75": 11.0, "n": 200},
        dur: {"median": 0.11, "p25": 0.09, "p75": 0.13, "n": 200},
    }
    path = tmp_path / "site_baseline.json"
    path.write_text(json.dumps({"playlists": {"11": {
        "champion": {"n_replays": 200, "stats": champ},
        "ssl": {"n_replays": 200, "stats": ssl},
    }}}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    stat_list._BASELINE_CACHE.clear()
    for i in range(4):
        game(con, at(days=5 - i), {pct: 3.4, pct_hi: 37.62, dist: 2418.0}, n=i)
        game(con, at(days=5 - i, hours=1),
             {"boost.small_pads_stolen": 7.4, "powerslide.total_duration": 0.121 * 20, "powerslide.press_count": 20},
             n=10 + i, source=SUBTR)
    got = stat_views.band_position(con, "2v2", "all", now=NOW.astimezone())
    by = {s["key"]: s for s in got["stats"]}
    # Percent under 10: peers row matches chart/Trends shown_number(..., mean=True)
    chart_pct = report_fmt.with_unit(report_fmt.shown_number(3.4, 0, mean=True), "%")
    chart_med = report_fmt.with_unit(report_fmt.shown_number(5.5, 0, mean=True), "%")
    p_row = by[pct]
    assert (p_row["mean_text"], p_row["lo_text"], p_row["median_text"], p_row["hi_text"], p_row["gap_text"],
            p_row["ssl_text"]) == (chart_pct, "4.2%", chart_med, "7.1%", f"{minus}2.1", "9.4%")
    # Count under 10: peers row uses 1 decimal across mean, ends, median, gap, ssl
    chart_cnt = report_fmt.shown_number(7.4, 0, mean=True)
    c_row = by[cnt]
    assert (c_row["mean_text"], c_row["lo_text"], c_row["median_text"], c_row["hi_text"], c_row["gap_text"],
            c_row["ssl_text"]) == (chart_cnt, "5.0", "7.8", "9.2", f"{minus}0.4", "9.5")
    # Distance, powerslide duration, and percent >= 10 with zero shown gap all read "same"
    d_row = by[dist]
    assert (d_row["mean_text"], d_row["lo_text"], d_row["median_text"], d_row["hi_text"], d_row["gap_text"]) == (
        f"24.2{nb}m", f"22.5{nb}m", f"24.2{nb}m", f"26.1{nb}m", "same")
    assert by[pct_hi]["gap_text"] == "same"
    assert by[dur]["gap_text"] == "same"


def test_band_position_trimmed_mean_side_and_session_precision_match(con, tmp_path, monkeypatch):
    """Progress peers rows format rank and target medians with _mean_text (matching Session) and derive gap_text from
    the shown numbers (_mean_diff): with an average of 4.02 ('4%'), a 4.14 rank median reads '4.1%' with gap '−0.1'
    and a 6.50 target median reads '6.5%', while >= 10% stays whole; range_side keeps row precision p."""
    from backpost import rank_benchmarks, stat_list
    pct, pct2 = "movement.percent_high_air", "movement.percent_supersonic_speed"
    champ = {
        pct: {"median": 4.14, "p25": 3.01, "p75": 5.37, "n": 200},
        pct2: {"median": 13.67, "p25": 12.0, "p75": 15.75, "n": 200},
    }
    gc = {
        pct: {"median": 3.8631, "p25": 3.0, "p75": 5.0, "n": 200},
        pct2: {"median": 13.67, "p25": 12.0, "p75": 15.75, "n": 200},
    }
    ssl = {
        pct: {"median": 6.50, "p25": 5.0, "p75": 8.0, "n": 200},
        pct2: {"median": 18.82, "p25": 16.0, "p75": 21.0, "n": 200},
    }
    path = tmp_path / "site_baseline.json"
    path.write_text(json.dumps({"playlists": {"11": {
        "champion": {"n_replays": 200, "stats": champ},
        "grand-champion": {"n_replays": 200, "stats": gc},
        "ssl": {"n_replays": 200, "stats": ssl},
    }}}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    stat_list._BASELINE_CACHE.clear()
    monkeypatch.setattr(stat_list, "better_side", lambda pid, key, path=None: "higher")
    monkeypatch.setattr(rank_benchmarks, "current_rank", lambda c, pl, player_id=None: (1300, 18, 1))
    # 1) 4.02 -> "4%", rank 4.14 -> "4.1%" (gap "−0.1"), target 6.50 -> "6.5%"; 9.96 -> "10%" (never "10.0%")
    for i in range(4):
        game(con, at(days=30 - i), {pct: 4.02, pct2: 9.96}, n=i)
    by = {s["key"]: s for s in stat_views.band_position(con, "2v2", "all", now=NOW.astimezone())["stats"]}
    assert (by[pct]["mean_text"], by[pct]["lo_text"], by[pct]["median_text"], by[pct]["hi_text"],
            by[pct]["gap_text"], by[pct]["ssl_text"]) == ("4%", "3%", "4.1%", "5%", "\u22120.1", "6.5%")
    assert (by[pct2]["mean_text"], by[pct2]["median_text"], by[pct2]["ssl_text"]) == ("10%", "14%", "19%")
    # Progress grand-champion matches Session: 3.8631 -> "3.9%", 6.50 -> "6.5%"
    by_gc = {s["key"]: s for s in stat_views.band_position(
        con, "2v2", "all", now=NOW.astimezone(), band="grand-champion")["stats"]}
    assert (by_gc[pct]["median_text"], by_gc[pct]["ssl_text"]) == ("3.9%", "6.5%")
    assert (by_gc[pct2]["median_text"], by_gc[pct2]["ssl_text"]) == ("14%", "19%")
    # 2) 5.45 -> "5.5%" above "3.0% to 5.4%": side follows row precision (better, not neutral at whole-number 5 == 5)
    for i in range(10):
        game(con, at(days=15 - i), {pct: 5.45}, n=20 + i)
    row_hi = next(s for s in stat_views.band_position(con, "2v2", "all", now=NOW.astimezone())["stats"]
                  if s["key"] == pct)
    assert (row_hi["mean_text"], row_hi["hi_text"], row_hi["side"]) == ("5.5%", "5.4%", "better")
    # 3) session_usual agrees with Progress: 3.8631% -> "3.9%", 6.50% -> "6.5%", >= 10% stays whole
    con.execute("DELETE FROM games")
    con.execute("DELETE FROM stat_values")
    con.commit()
    stat_views._CACHE.clear()
    for i in range(12):
        game(con, at(days=20 - i), {pct: 3.0 + 1.0 * (i % 2), pct2: 12.0 + 2.0 * (i % 2)}, n=100 + i)
    sid = [game(con, at(hours=1), {pct: 3.4, pct2: 15.0}, n=200)]
    s_rows = {r["key"]: r for r in stat_views.session_usual(con, sid, band="grand-champion")["rows"]}
    assert (s_rows[pct]["band_text"], s_rows[pct]["ssl_text"]) == ("3.9%", "6.5%")
    assert (s_rows[pct2]["band_text"], s_rows[pct2]["ssl_text"]) == ("14%", "19%")


# --- the shared load: pywebview answers each page call on a thread of its own, so pages that open together (Home and
# Session at a game close) miss the cache together. Source: the shared page load task: one caller computes a missing
# load and the callers with the same stamp wait for it; release the waiters on an error; reject a late result of an
# older stamp.

def _read_on_own_connection(path):
    def read():
        ro = db.connect_readonly(path)
        try:
            return stat_views.owner_games(ro)
        finally:
            ro.close()
    return read


def _shared_load_world(con, tmp_path, monkeypatch, fail=None):
    for i in range(4):
        game(con, at(days=1 + i), {SCORE: 500 + i, SPEED: 1400 + i}, n=i)
    monkeypatch.setattr(stat_views, "_CACHE", {})
    held = HeldLoad(stat_views._read_games, fail=fail)
    seen = SeenWaits(stat_views._Load)
    monkeypatch.setattr(stat_views, "_read_games", held)
    monkeypatch.setattr(stat_views, "_Load", seen)
    return tmp_path / brand.DB_NAME, held, seen


def _lone_read(path, held):
    ro = db.connect_readonly(path)
    try:
        return held.real(ro)
    finally:
        ro.close()


def test_two_reads_that_miss_together_share_one_load(con, tmp_path, monkeypatch):
    path, held, seen = _shared_load_world(con, tmp_path, monkeypatch)
    first, first_out = in_thread(_read_on_own_connection(path))
    assert held.started.wait(10)
    second, second_out = in_thread(_read_on_own_connection(path))
    assert seen.waiting.wait(10), "the second read must wait for the load in flight"
    held.release.set()
    first.join(10)
    second.join(10)
    assert not first.is_alive() and not second.is_alive()
    lone = _lone_read(path, held)
    assert held.calls == 1
    assert len(lone) == 4 and first_out["value"] == second_out["value"] == lone


def test_a_failed_load_releases_its_waiter_which_reads_on_its_own(con, tmp_path, monkeypatch):
    path, held, seen = _shared_load_world(con, tmp_path, monkeypatch, fail=sqlite3.OperationalError("disk I/O error"))
    first, first_out = in_thread(_read_on_own_connection(path))
    assert held.started.wait(10)
    second, second_out = in_thread(_read_on_own_connection(path))
    assert seen.waiting.wait(10)
    held.release.set()
    first.join(10)
    second.join(10)
    assert not second.is_alive(), "the waiter must be released when the load it waits for fails"
    assert isinstance(first_out.get("error"), sqlite3.OperationalError)
    assert held.calls == 2  # the failed load and the waiter's own read
    assert len(second_out["value"]) == 4 and second_out["value"] == _lone_read(path, held)


def test_a_late_result_of_an_older_stamp_does_not_replace_the_newer_one(con, tmp_path, monkeypatch):
    path, held, _seen = _shared_load_world(con, tmp_path, monkeypatch)
    older, older_out = in_thread(_read_on_own_connection(path))
    assert held.started.wait(10)  # the older load holds its 4 games
    game(con, at(hours=1), {SCORE: 600, SPEED: 1500}, n=9)  # a new game: a newer stamp
    newer = _read_on_own_connection(path)()
    held.release.set()
    older.join(10)
    assert not older.is_alive()
    assert len(older_out["value"]) == 4 and len(newer) == 5
    loads = held.calls
    assert _read_on_own_connection(path)() == newer
    assert held.calls == loads, "the cache must keep the newer stamp's games"


def test_the_cache_keeps_only_a_stamp_known_to_be_newer(monkeypatch):
    # The turns taken before and after each stamp read order two reads only when one read began after the other ended
    monkeypatch.setattr(stat_views, "_CACHE", {})
    stat_views._keep("db", ("db", "new"), ["new"], (3, 6))
    stat_views._keep("db", ("db", "old"), ["old"], (1, 2))  # ended before the cached read began: a late older result
    assert stat_views._CACHE["db"][1] == ["new"]
    stat_views._keep("db", ("db", "other"), ["other"], (4, 5))  # overlaps with another stamp: no order is known
    assert "db" not in stat_views._CACHE
    stat_views._keep("db", ("db", "new"), ["new"], (3, 6))
    stat_views._keep("db", ("db", "newer"), ["newer"], (7, 8))  # began after the cached read ended
    assert stat_views._CACHE["db"][1] == ["newer"]
