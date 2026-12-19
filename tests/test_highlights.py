"""Tests of the stat highlights: the engine and the UI."""
import dataclasses
import json
import re
from datetime import datetime, timedelta, timezone
import pytest
from backpost import db, highlights, matches, rank_benchmarks, site_stats, stat_list, stats_store
from backpost.highlights import Candidate


# --- highlights ---
# Stat highlights (backpost/highlights.py) and their payload fields in backpost/matches.py.
#
# The candidates are the site-set keys a surface shows (stat_list.KEPT of SHOWN, no HIDDEN key, no 'backpost'
# key), the values
# come from stat_values through stat_list.owner_match_values (only for a match with the owner's 'site_aligned' rows),
# the own reference is the mean of the key's last 20 values, the band reference is the site baseline file (median,
# p25-p75 spread as the scale), the labels come from the stat registry (stat_list.SITE_STATS).
START = datetime(2026, 10, 1, 12, 0, 0)
ME = "Epic:me"
BEHIND = "positioning.percent_behind_ball"
SPEED = "movement.avg_speed"
MOST_BACK = "positioning.percent_most_back"
# The database tests use kept stats (stat_list.KEPT; a cut key is no candidate): a percent, a distance (m, one
# decimal, scale 0.01) and a percent the band file holds with no spread, all three of the aligned source (stats_store
# keeps a 'site_aligned' row of an aligned key only); the pick-rule tests keep their keys (pure)
KP = "positioning.percent_neutral_third"
KD = "positioning.avg_distance_to_ball"
KF = "movement.percent_low_air"
SMALL = "boost.count_stolen_small"  # a parser-pair (subtr) count: boost.small_pads_stolen


def keep_all(cands, limit):
    """Stand-in pick rule for the tests around the rule: every candidate, given order, cut to `limit`."""
    return list(cands)[:limit]


@pytest.fixture
def con(tmp_path):
    c = db.connect(tmp_path / "backpost.db")
    yield c
    c.close()


@pytest.fixture
def band_file(tmp_path, monkeypatch):
    """A baseline file with 3v3 champion cells for KP and KD; the own band is champion."""
    monkeypatch.setattr(rank_benchmarks, "current_band", lambda con, pl, player_id=None: "champion")
    data = {"built_at": "2026-11-17T05:05:20+00:00", "replay_dates": {"from": "2025-06-01", "to": "2026-04-19"},
            "playlists": {"13": {"champion": {"n_replays": 100, "stats": {
                KP: {"median": 50.0, "p25": 40.0, "p75": 60.0, "n": 400},
                KD: {"median": 1600.0, "p25": 1500.0, "p75": 1700.0, "n": 400},
                KF: {"median": 30.0, "p25": 30.0, "p75": 30.0, "n": 400}}}}}}
    path = tmp_path / "site_baseline.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    return path


@pytest.fixture
def no_band(tmp_path, monkeypatch):
    monkeypatch.setattr(rank_benchmarks, "current_band", lambda con, pl, player_id=None: "champion")
    path = tmp_path / "empty_baseline.json"
    path.write_text(json.dumps({"playlists": {}}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)


def _at(i: int) -> str:
    return (START + timedelta(hours=i)).strftime("%Y-%m-%d %H-%M-%S")


def _game(con, i, values=None, playlist=13, player=ME, source=site_stats.SOURCE, extra=None):
    """A games row and its owner's stat rows: `values` {site key: value} under `source` (None: no stat rows);
    `extra` {source: {key: value}} adds rows of other sources."""
    key = f"G-{playlist}-{player}-{i}"
    row = dict(path=f"{key}.replay", player_id=player, played_at=_at(i), playlist_id=playlist,
               team_size=3 if playlist == 13 else 2, duration_s=300.0, won=1, own_score=2, opp_score=1,
               active_seconds=290.0, game_key=key)
    gid = db.insert_game(con, row)
    for src, vals in ([(source, values)] if values is not None else []) + list((extra or {}).items()):
        stats_store.write_stats(con, key, [{"player": player, "key": k, "value": float(v), "is_owner": True}
                                           for k, v in vals.items()], src, "t", played_at=_at(i))
    con.commit()
    return gid


def _row(con, gid) -> dict:
    cols = [c[1] for c in con.execute("PRAGMA table_info(games)")]
    return dict(zip(cols, con.execute("SELECT * FROM games WHERE id = ?", (gid,)).fetchone()))


def _by_key(cands):
    return {c.key: c for c in cands}


# ---------------------------------------------------------------- the candidate keys

def test_candidate_keys_are_the_kept_stats_of_the_shown_site_set():
    keys = highlights.shown_keys()
    assert keys == ((stat_list.SHOWN - stat_list.HIDDEN) - {stat_list.PLAY}) & set(stat_list.KEPT)
    assert keys == set(stat_list.KEPT)
    assert not keys & stat_list.HIDDEN
    assert not [k for k in keys if k.startswith(("kickoff.", "turnover."))]  # no 'backpost' key (owner rule 108/109)
    assert all(k in stat_list.SITE_STATS for k in keys)


def test_hidden_detector_and_unknown_keys_never_become_candidates(con, no_band):
    gid = _game(con, 10, {KP: 55.0, "boost.avg_amount": 40.0, "kickoff.first_touch": 1.0},
                extra={"backpost": {"kickoff.first_touch": 1.0, "turnover.count": 3.0},
                       "subtr": {"touch.aerial_touch_count": 20.0}})
    keys = {c.key for c in highlights.candidates(con, _row(con, gid))}
    assert KP in keys
    assert not keys & stat_list.HIDDEN and not [k for k in keys if not k.startswith(tuple(stat_list.GROUPS))]
    assert keys <= highlights.shown_keys()


# ---------------------------------------------------------------- the fallback: no site_aligned rows

def test_game_without_site_aligned_rows_has_no_highlight(con, band_file):
    for i in range(6):
        _game(con, i, {KP: 40.0})
    # only old replay-metric rows and parser rows: no 'site_aligned' rows of the owner
    gid = _game(con, 10, None, extra={"replay": {"percent_behind_ball": 90.0},
                                      "subtr": {"core.goals": 3.0}})
    game = _row(con, gid)
    assert highlights.candidates(con, game) == []
    assert highlights.match_highlights(con, game) == []
    assert matches.stat_highlights(con, game) == []
    bare = _game(con, 11, None)  # no stat rows at all
    assert highlights.match_highlights(con, _row(con, bare)) == []


def test_history_games_without_site_aligned_rows_stay_out(con, no_band):
    for i in range(6):
        _game(con, i, None, extra={"replay": {"percent_behind_ball": 10.0}})  # surfaces read it; no aligned rows
    gid = _game(con, 10, {KP: 50.0})
    c = _by_key(highlights.candidates(con, _row(con, gid)))[KP]
    assert c.own_n == 0 and c.own_mean is None


# ---------------------------------------------------------------- own baseline

def test_own_baseline_is_last_20_values_same_playlist_before_the_match(con, no_band):
    for i in range(25):  # 25 earlier games: behind ball 0..24; the last 20 are 5..24
        _game(con, i, {KP: float(i)})
    gid = _game(con, 30, {KP: 50.0})
    for i in range(31, 35):  # later games: never in the baseline
        _game(con, i, {KP: 1000.0})
    for i in range(10):  # another playlist and another player: never in the baseline
        _game(con, 100 + i, {KP: 900.0}, playlist=11)
        _game(con, 200 + i, {KP: 800.0}, player="Epic:other")
    c = _by_key(highlights.candidates(con, _row(con, gid)))[KP]
    assert c.own_n == 20
    vals = list(range(5, 25))
    mean = sum(vals) / 20
    assert c.own_mean == pytest.approx(mean)
    assert c.own_sd == pytest.approx((sum((v - mean) ** 2 for v in vals) / 19) ** 0.5)
    assert c.own_diff == pytest.approx(50.0 - mean)
    assert c.own_z == pytest.approx(c.own_diff / c.own_sd)
    assert c.value == 50.0


def test_own_baseline_counts_the_last_20_games_of_that_key(con, no_band):
    for i in range(30):  # KD only in the even games: its last 20 values reach further back
        _game(con, i, {KP: 40.0, **({KD: float(i)} if i % 2 == 0 else {})})
    gid = _game(con, 40, {KP: 45.0, KD: 100.0})
    cands = _by_key(highlights.candidates(con, _row(con, gid)))
    assert cands[KP].own_n == 20
    assert cands[KD].own_n == 15 and cands[KD].own_mean == pytest.approx(sum(range(0, 30, 2)) / 15)


def test_own_baseline_leaves_out_abandoned_games(con, no_band, monkeypatch):
    ids = [_game(con, i, {KP: 10.0}) for i in range(6)]
    gid = _game(con, 10, {KP: 50.0})
    monkeypatch.setattr(matches, "abandoned_ids", lambda con: {ids[0], ids[1]})
    c = _by_key(highlights.candidates(con, _row(con, gid)))[KP]
    assert c.own_n == 4 and c.own_mean is None  # 6 games, 2 abandoned: below the floor


def test_fewer_than_5_games_give_no_own_baseline(con, no_band):
    # The own baseline needs 5 earlier values of the key (highlights.OWN_MIN_GAMES): 4 give none, 5 give the mean
    for i in range(4):
        _game(con, i, {KP: 40.0})
    gid = _game(con, 10, {KP: 50.0})
    c = _by_key(highlights.candidates(con, _row(con, gid)))[KP]
    assert c.own_n == 4
    assert (c.own_mean, c.own_sd, c.own_diff, c.own_z) == (None, None, None, None)
    _game(con, 5, {KP: 40.0})
    c = _by_key(highlights.candidates(con, _row(con, gid)))[KP]
    assert c.own_n == 5 and c.own_mean == pytest.approx(40.0)
    assert c.own_sd == 0.0 and c.own_z is None  # no spread: no z


def test_unreadable_played_at_gives_no_own_baseline(con, no_band):
    for i in range(6):
        _game(con, i, {KP: 40.0})
    gid = _game(con, 10, {KP: 45.0})
    game = {**_row(con, gid), "played_at": None}
    assert _by_key(highlights.candidates(con, game))[KP].own_n == 0


# ---------------------------------------------------------------- band baseline (site_baseline.json)

def test_band_median_and_spread_from_the_site_baseline(con, band_file):
    gid = _game(con, 10, {KP: 55.0, KD: 1400.0, KF: 35.0, "movement.percent_high_air": 45.0})
    cands = _by_key(highlights.candidates(con, _row(con, gid)))
    bb = cands[KP]
    assert (bb.band, bb.band_median, bb.band_spread, bb.band_diff) == ("champion", 50.0, 20.0, 5.0)
    assert bb.band_z == pytest.approx(0.25)
    assert cands[KD].band_z == pytest.approx(-1.0)  # (1400 - 1600) / 200
    mb = cands[KF]  # p25 == p75: a median, no scale
    assert mb.band_median == 30.0 and mb.band_spread is None and mb.band_z is None
    other = cands["movement.percent_high_air"]  # a key the file does not hold
    assert other.band is None and other.band_median is None and other.band_diff is None


def test_playlist_outside_the_baseline_has_no_band(con, band_file):
    gid = _game(con, 10, {KP: 55.0}, playlist=11)  # the file holds 3v3 only
    assert all(c.band_median is None for c in highlights.candidates(con, _row(con, gid)))
    casual = _game(con, 11, {KP: 55.0}, playlist=3)
    assert all(c.band_median is None for c in highlights.candidates(con, _row(con, casual)))


# ---------------------------------------------------------------- payload and labels

def test_payload_fields_labels_and_display_units(con, monkeypatch, band_file):
    monkeypatch.setattr(highlights, "pick_highlights", keep_all)
    for i in range(6):
        _game(con, i, {KD: 1500.0}, extra={"subtr": {"boost.small_pads_stolen": 1.0, "core.goals": 1.0}})
    gid = _game(con, 10, {KD: 1400.0}, extra={"subtr": {"boost.small_pads_stolen": 3.0, "core.goals": 3.0}})
    got = {h["key"]: h for h in highlights.match_highlights(con, _row(con, gid), limit=99)}
    assert "core.goals" not in got  # a cut stat is no highlight
    sp = got[KD]
    assert set(sp) == {"key", "measure_keys", "label", "short", "unit", "precision", "direction", "value", "value_text",
                       "own_mean",
                       "own_mean_text", "own_n", "own_diff", "own_diff_text", "own_good", "band", "band_label",
                       "band_median", "band_median_text", "band_date", "band_replay_dates", "band_diff",
                       "band_diff_text", "band_good", "good"}
    words = stat_list.SITE_STATS[KD]
    assert (sp["label"], sp["short"], sp["unit"], sp["precision"]) == (words["label"], words["short"], "m", 1)
    # A no-break space between a number and its word unit
    assert (sp["value"], sp["value_text"]) == (14.0, "14.0 m")  # 1400 uu x 0.01
    assert (sp["own_mean"], sp["own_n"], sp["own_diff"], sp["own_diff_text"]) == (15.0, 6, -1.0, "−1.0 m")
    assert (sp["band"], sp["band_label"], sp["band_median"], sp["band_median_text"]) == (
        "champion", "Champion", 16.0, "16.0 m")
    assert (sp["band_diff"], sp["band_diff_text"]) == (-2.0, "−2.0 m")  # 14.0 vs 16.0 as shown
    assert sp["band_date"] == "2026-11-17T05:05:20+00:00"
    assert sp["band_replay_dates"] == {"from": "2025-06-01", "median": None, "to": "2026-04-19"}
    # A file without the rank ladder gives no better side, so no colour flag; the usual never has one
    assert (sp["direction"], sp["own_good"], sp["band_good"], sp["good"]) == (None, None, None, None)
    small = got[SMALL]  # a parser-pair key: read like every surface reads it
    assert (small["label"], small["value_text"], small["own_diff_text"]) == ("Small pads stolen", "3", "+2")
    assert small["band"] is None and small["band_label"] is None and small["band_date"] is None
    json.dumps(list(got.values()))


def _ladder_file(tmp_path, monkeypatch, medians: dict) -> None:
    """A 3v3 band file with every rank of the ladder: {key: (Bronze median, step per rank)}; p25-p75 of 1."""
    cells = {b: {"n_replays": 200, "stats": {k: {"median": lo + i * step, "p25": lo + i * step - 0.5,
                                                   "p75": lo + i * step + 0.5, "n": 400}
                                               for k, (lo, step) in medians.items()}}
             for i, b in enumerate(rank_benchmarks.BAND_ORDER)}
    path = tmp_path / "ladder_baseline.json"
    path.write_text(json.dumps({"playlists": {"13": cells}}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    monkeypatch.setattr(rank_benchmarks, "current_band", lambda con, pl, player_id=None: "champion")


def test_band_good_follows_the_better_side_of_the_band_median(con, monkeypatch, tmp_path):
    """Direction is stat_list.better_side of the game's playlist; band_good and good say
    whether the shown value is on that side of the band median: True above for a higher-is-better stat, True below
    for a lower-is-better stat, False on the other side, None for a stat with no side or a shown difference of 0.
    own_good stays None (the usual has no colour)."""
    monkeypatch.setattr(highlights, "pick_highlights", keep_all)
    up, down, flat = KP, KD, KF
    _ladder_file(tmp_path, monkeypatch, {up: (20.0, 3.0), down: (2000.0, -100.0), flat: (30.0, 0.0)})
    champion = rank_benchmarks.BAND_ORDER.index("champion")
    assert [stat_list.better_side(13, k) for k in (up, down, flat)] == ["higher", "lower", None]
    up_med, down_med = 20.0 + champion * 3.0, 2000.0 - champion * 100.0

    def flags(i, values):
        gid = _game(con, i, values)
        return {h["key"]: (h["direction"], h["band_good"], h["good"], h["own_good"])
                for h in highlights.match_highlights(con, _row(con, gid), limit=99)}

    above = flags(10, {up: up_med + 6, down: down_med + 100, flat: 36.0})
    assert above[up] == ("higher", True, True, None)
    assert above[down] == ("lower", False, False, None)
    assert above[flat] == (None, None, None, None)
    below = flags(11, {up: up_med - 6, down: down_med - 100, flat: 24.0})
    assert below[up] == ("higher", False, False, None)
    assert below[down] == ("lower", True, True, None)
    assert [highlights.band_good("higher", v, 10, 20) for v in (10, 15, 20, None, True)] == [None] * 5
    assert highlights.band_good("higher", 25, None, 20) is None
    assert highlights.band_good(None, 25, 10, 20) is None
    assert highlights.band_good("lower", 5, 10, 20) is True
    assert highlights.band_good("lower", 25, 10, 20) is False


def test_highlight_usual_takes_the_mean_decimal_rule(con, monkeypatch, no_band):
    """The highlight's usual is a mean over the own games, so it takes the mean decimal rule (as
    the usual table): a usual of 0.7 small pads reads '0.7', not '1', and the difference is the one of the two
    texts."""
    monkeypatch.setattr(highlights, "pick_highlights", keep_all)
    for i, pads in enumerate([1, 0, 1, 1, 0, 1, 1, 0, 1, 1]):  # a mean of 0.7
        _game(con, i, {KP: 55.0}, extra={"subtr": {"boost.small_pads_stolen": float(pads)}})
    gid = _game(con, 20, {KP: 50.0}, extra={"subtr": {"boost.small_pads_stolen": 1.0}})
    got = {h["key"]: h for h in highlights.match_highlights(con, _row(con, gid), limit=99)}
    small = got[SMALL]
    assert (small["value"], small["value_text"]) == (1, "1")
    assert (small["own_mean"], small["own_mean_text"], small["own_n"]) == (0.7, "0.7", 10)
    assert (small["own_diff"], small["own_diff_text"]) == (0.3, "+0.3")  # 1 against 0.7 as shown
    third = got[KP]  # 55%: a mean of 10 or more stays whole
    assert (third["own_mean"], third["own_diff"], third["own_diff_text"]) == (55, -5, "−5")


def test_labels_come_from_the_stat_registry(con, monkeypatch, band_file):
    monkeypatch.setattr(highlights, "pick_highlights", keep_all)
    keys = sorted(highlights.shown_keys() & stat_list.ALIGNED_KEYS)  # the keys the aligned source holds
    gid = _game(con, 10, {k: 1.0 for k in keys})
    got = highlights.match_highlights(con, _row(con, gid), limit=999)
    assert {h["key"] for h in got} == set(keys)
    for h in got:
        w = stat_list.SITE_STATS[h["key"]]
        assert (h["label"], h["short"]) == (w["label"], w["short"])  # the one source's full and tile names
        assert h["unit"] == w["unit"] and h["precision"] == w["precision"]


def test_seconds_and_distances_read_in_their_units(con, monkeypatch, no_band):
    monkeypatch.setattr(highlights, "pick_highlights", keep_all)
    gid = _game(con, 10, {"movement.avg_powerslide_duration": 1.234, "positioning.avg_distance_to_ball": 2345.0},
                extra={"subtr": {"powerslide.total_duration": 12.34, "powerslide.press_count": 10.0}})
    got = {h["key"]: h for h in highlights.match_highlights(con, _row(con, gid), limit=99)}
    assert got["movement.avg_powerslide_duration"]["value_text"] == "1.23 s"  # a no-break space
    # 2345 x 0.01 = 23.45: ties away from zero on the number as it reads (report_fmt.shown_number), so 23.5
    assert got["positioning.avg_distance_to_ball"]["value_text"] == "23.5 m"


def test_match_highlights_keeps_only_given_candidates_and_limit(con, monkeypatch, no_band):
    gid = _game(con, 10, {KP: 60.0, KD: 1400.0})
    fake = Candidate(key="core.goals", value=9.0, own_n=0, own_mean=None, own_sd=None, own_diff=None, own_z=None,
                     band=None, band_median=None, band_spread=None, band_diff=None, band_z=None)
    monkeypatch.setattr(highlights, "pick_highlights", lambda cands, limit: [fake] + list(cands) + list(cands))
    got = highlights.match_highlights(con, _row(con, gid), limit=3)
    keys = [h["key"] for h in got]
    assert "core.goals" not in keys and len(keys) == len(set(keys)) <= 3


TONE = re.compile(r"\b(better|worse|improve\w*|should|try|need\w*|great|nice|good|bad|poor|weak|strong|focus|"
                  r"keep|stop|must|practi[cs]e|drill|coach\w*|tip|well done|fix)\b", re.I)


def test_no_advice_or_tone_words_in_any_highlight_field(con, monkeypatch, band_file):
    monkeypatch.setattr(highlights, "pick_highlights", keep_all)
    keys = sorted(highlights.shown_keys() & stat_list.ALIGNED_KEYS)  # the keys the aligned source holds
    for i in range(6):
        _game(con, i, {k: 10.0 + i for k in keys})
    gid = _game(con, 10, {k: 30.0 for k in keys})
    got = highlights.match_highlights(con, _row(con, gid), limit=999)
    assert {h["key"] for h in got} == set(keys)
    for h in got:
        for field, value in h.items():
            texts = [value] if isinstance(value, str) else (
                [v for v in value.values() if isinstance(v, str)] if isinstance(value, dict) else [])
            for text in texts:
                if field in ("label", "short"):  # registry words: no tone word; a long name is allowed
                    assert not TONE.search(text), f"{h['key']}.{field}: {text!r}"
                    continue
                assert not TONE.search(text), f"{h['key']}.{field}: {text!r}"
                assert not re.search(r"[.!?](\s|$)", text), f"sentence in {h['key']}.{field}: {text!r}"
                assert len(text.split()) <= 5, f"{h['key']}.{field}: {text!r}"


# ---------------------------------------------------------------- matches payload

def test_home_insights_and_match_detail_carry_highlights(con, monkeypatch, no_band, tmp_path):
    monkeypatch.setattr(highlights, "pick_highlights", keep_all)
    for i in range(6):
        _game(con, i, {KP: 40.0})
    gid = _game(con, 10, {KP: 60.0})
    game = _row(con, gid)
    home = matches.home_insights(con, game)
    assert isinstance(home["highlights"], list) and home["highlights"]
    assert home["highlights"] == highlights.match_highlights(con, game)
    assert len(home["highlights"]) <= highlights.LIMIT
    assert "stats" in home
    detail = matches.match_detail(con, gid, tmp_path / "reports")
    assert detail["ok"] is True and detail["highlights"] == home["highlights"]
    assert detail["priority"] is None and detail["verdict"]["line"] is None
    json.dumps(detail["highlights"])


def test_payload_highlights_none_when_the_rule_fails(con, monkeypatch, no_band):
    def boom(cands, limit):
        raise RuntimeError("rule fault")
    monkeypatch.setattr(highlights, "pick_highlights", boom)
    gid = _game(con, 10, {KP: 60.0})
    assert matches.stat_highlights(con, _row(con, gid)) is None
    assert matches.home_insights(con, _row(con, gid))["highlights"] is None


def test_overlay_payload_carries_highlights(con, no_band):
    from backpost import debrief
    for i in range(6):
        _game(con, i, {KP: 40.0 + i})
    gid = _game(con, 10, {KP: 70.0})
    data = debrief.build(con, gid, frames=False)
    assert data["highlights"] == highlights.match_highlights(con, _row(con, gid))
    assert data["highlights"] and data["highlights"][0]["key"] == KP
    assert data["verdict"]["line"] is None and data["pill_lead"]  # no coach line
    json.dumps(data["highlights"])


def test_no_highlight_warning_in_a_normal_run(con, no_band, monkeypatch):
    said = []
    monkeypatch.setattr(matches, "warn", lambda *a, **k: said.append((a, k)))
    for i in range(6):
        _game(con, i, {KP: 40.0 + i})
    gid = _game(con, 10, {KP: 70.0})
    got = matches.stat_highlights(con, _row(con, gid))
    assert isinstance(got, list) and got
    assert said == []


def test_all_weak_match_gives_empty_payload_lists_and_no_warning(con, no_band, monkeypatch):
    from backpost import debrief
    said = []
    monkeypatch.setattr(matches, "warn", lambda *a, **k: said.append((a, k)))
    keys = sorted(highlights.shown_keys() & stat_list.ALIGNED_KEYS)  # the keys the aligned source holds
    for i in range(6):  # every stat alternates 10 / 20: mean 15, sd about 5.5
        _game(con, i, {k: 10.0 if i % 2 else 20.0 for k in keys})
    gid = _game(con, 10, {k: 15.5 for k in keys})  # z about 0.09 everywhere, no band
    assert highlights.candidates(con, _row(con, gid))  # there are candidates, all weak
    assert highlights.match_highlights(con, _row(con, gid)) == []
    assert matches.stat_highlights(con, _row(con, gid)) == []
    assert matches.home_insights(con, _row(con, gid))["highlights"] == []
    assert debrief.build(con, gid, frames=False)["highlights"] == []
    assert not [s for s in said if "highlights" in str(s)], said


def test_abandoned_match_has_no_highlights_and_its_list_line_says_so(con, no_band, monkeypatch, tmp_path):
    """An abandoned game has no stat highlight; its Matches row's "Stat that stood out" line reads
    "Match abandoned" (the row's note), paged and unpaged. Every other row has no note."""
    from backpost import debrief
    for i in range(6):
        _game(con, i, {KP: 40.0 + i})
    gid = _game(con, 10, {KP: 70.0})
    assert matches.stat_highlights(con, _row(con, gid))  # a strong highlight while not abandoned
    monkeypatch.setattr(matches, "abandoned_ids", lambda con: {gid})
    assert matches.stat_highlights(con, _row(con, gid)) == []
    assert debrief.build(con, gid, frames=False)["highlights"] == []
    for read in ({}, {"limit": 50}):
        rows = {r["game_id"]: r for s in matches.match_list(con, tmp_path, **read)["sessions"] for r in s["rows"]}
        assert rows[gid]["result"] == matches.ABANDONED and rows[gid]["highlight"] is None, rows[gid]
        assert rows[gid]["note"] == "Match abandoned", rows[gid]
        assert all("note" not in r for k, r in rows.items() if k != gid), rows


def test_highlights_module_has_no_rank_medians_path(con, no_band, monkeypatch):
    """The highlights of a match never read the rank medians: with every function
    of rank_benchmarks broken, the pick is the same (the own rank tier is no_band's fake)."""
    from backpost import rank_benchmarks
    for i in range(6):
        _game(con, i, {KP: 40.0 + i})
    gid = _game(con, 10, {KP: 70.0})
    before = highlights.match_highlights(con, _row(con, gid))

    def boom(*a, **k):
        raise AssertionError("the highlights read the rank medians")
    for mod in (rank_benchmarks,):
        for name in dir(mod):
            if not name.startswith("_") and callable(getattr(mod, name)) and getattr(getattr(mod, name), "__module__", "") == mod.__name__:
                monkeypatch.setattr(mod, name, boom)
    assert highlights.match_highlights(con, _row(con, gid)) == before and before  # the rank tier read: no_band


# The bridge.ts type pin left: the drawn highlight tiles read each payload field (tools/ui_highlights.mjs,
# the highlights ui tests below).


# ---------------------------------------------------------------- the pick rule

def _cand(key, value, own_mean=None, own_sd=None, band_median=None, band_spread=None, own_n=20):
    diff = None if own_mean is None else value - own_mean
    z = None if diff is None or not own_sd else diff / own_sd
    bd = None if band_median is None else value - band_median
    return Candidate(key=key, value=value, own_n=own_n if own_mean is not None else 0, own_mean=own_mean,
                     own_sd=own_sd, own_diff=diff, own_z=z, band="champion" if band_median is not None else None,
                     band_median=band_median, band_spread=band_spread, band_diff=bd,
                     band_z=None if bd is None or not band_spread else bd / band_spread)


SET = [
    _cand(BEHIND, 40.0, own_mean=60.0, own_sd=4.0, band_median=58.0, band_spread=10.0),
    _cand("movement.percent_supersonic_speed", 12.1, own_mean=12.0, own_sd=3.0, band_median=12.0, band_spread=4.0),
    _cand(SPEED, 1500.0, own_mean=1500.0, own_sd=50.0, band_median=1500.0, band_spread=100.0),
    _cand("boost.bcpm", 420.0, own_mean=380.0, own_sd=30.0),
    _cand("boost.amount_stolen", 900.0, band_median=600.0, band_spread=200.0),
    _cand("boost.percent_zero_boost", 4.0, own_mean=12.0, own_sd=3.0, band_median=10.0, band_spread=5.0),
]


@pytest.mark.parametrize("limit", [0, 1, 2, 3, 10])
def test_pick_returns_at_most_limit_given_candidates(limit):
    got = highlights.pick_highlights(list(SET), limit)
    assert isinstance(got, list) and len(got) <= limit
    assert all(c in SET for c in got)
    assert len({c.key for c in got}) == len(got)


def test_a_match_shows_3_highlights_by_default(con, no_band):
    # Three highlights per match by default (highlights.LIMIT): four kept keys far from their own baseline give three
    mates = "positioning.avg_distance_to_mates"
    for i in range(6):
        _game(con, i, {k: 40.0 + i for k in (KP, KD, KF, mates)})
    gid = _game(con, 10, {KP: 90.0, KD: 400.0, KF: 90.0, mates: 400.0})
    assert len(highlights.pick_highlights(highlights.candidates(con, _row(con, gid)), 10)) == 4
    assert len(highlights.match_highlights(con, _row(con, gid))) == 3


def test_pick_never_takes_a_zero_difference():
    got = highlights.pick_highlights(list(SET), 10)
    assert SPEED not in {c.key for c in got}  # equal to own mean and band median
    flat = [_cand("boost.bcpm", 400.0, own_mean=400.0, own_sd=20.0, band_median=400.0, band_spread=50.0)]
    assert highlights.pick_highlights(flat, 3) == []
    assert highlights.pick_highlights([], 3) == []


def test_pick_is_deterministic_and_order_free():
    first = highlights.pick_highlights(list(SET), 3)
    assert all(highlights.pick_highlights(list(SET), 3) == first for _ in range(5))
    assert highlights.pick_highlights(list(reversed(SET)), 3) == first


def test_pick_cap_makes_freak_values_tie_and_key_decides():
    # A size above 4 counts as 4 (highlights.PICK_CAP): z 4 ties a z 980 freak and the key decides; z 3.9 stays below
    freak = _cand(BEHIND, 2000.0, own_mean=40.0, own_sd=2.0)  # z 980
    at_cap = _cand("boost.bcpm", 440.0, own_mean=400.0, own_sd=10.0)  # z 4
    under_cap = _cand("boost.bcpm", 439.0, own_mean=400.0, own_sd=10.0)  # z 3.9
    assert [c.key for c in highlights.pick_highlights([freak, at_cap], 2)] == ["boost.bcpm", BEHIND]
    assert [c.key for c in highlights.pick_highlights([under_cap, freak], 2)] == [BEHIND, "boost.bcpm"]


def test_pick_band_scale_is_the_p25_p75_spread():
    # band only: 1.5 spreads from the median reads as 1.5, beats an own z of 1.2
    band = _cand("boost.amount_stolen", 100.0 + 1.5 * 40.0, band_median=100.0, band_spread=40.0)
    own = _cand("boost.bcpm", 412.0, own_mean=400.0, own_sd=10.0)
    assert [c.key for c in highlights.pick_highlights([own, band], 2)] == ["boost.amount_stolen", "boost.bcpm"]
    # the larger of the two sizes counts: own z 0.5 with a band gap of 2 spreads reads as 2
    both = _cand(SPEED, 1200.0, own_mean=1150.0, own_sd=100.0, band_median=1000.0, band_spread=100.0)
    assert [c.key for c in highlights.pick_highlights([own, both], 2)] == [SPEED, "boost.bcpm"]
    # a band gap of 0.4 spreads is below the minimum strength: no highlight
    steady = _cand("boost.percent_zero_boost", 12.0, band_median=10.0, band_spread=5.0)
    assert [c.key for c in highlights.pick_highlights([steady, own], 2)] == ["boost.bcpm"]
    # a band with no spread (p25 == p75) gives no band size
    nospread = _cand(MOST_BACK, 50.0, band_median=30.0, band_spread=None)
    assert highlights.pick_highlights([nospread], 3) == []


def test_pick_minimum_strength():
    m = 0.5  # below half a scale unit a difference is no highlight (highlights.PICK_MIN_STRENGTH)
    below = _cand("boost.bcpm", 400.0 + 10.0 * (m - 0.001), own_mean=400.0, own_sd=10.0)
    at = _cand(SPEED, 1500.0 + 100.0 * m, own_mean=1500.0, own_sd=100.0)
    assert highlights.pick_highlights([below], 3) == []
    assert highlights.pick_highlights([at], 3) == [at]
    band_below = _cand("boost.amount_stolen", 100.0 + 10.0 * (m - 0.01), band_median=100.0, band_spread=10.0)
    band_at = _cand("boost.amount_stolen", 100.0 + 10.0 * m, band_median=100.0, band_spread=10.0)
    assert highlights.pick_highlights([band_below], 3) == []
    assert highlights.pick_highlights([band_at], 3) == [band_at]
    weak = [_cand(f"k{i}", 401.0, own_mean=400.0, own_sd=10.0) for i in range(5)]  # z 0.1 each
    assert highlights.pick_highlights(weak, 3) == []


def test_pick_prefers_nonzero_shown_band_diff_and_skips_zero_shown_diffs():
    # Tied with rank median at shown precision (0.11 s vs 0.11 s -> 0.00 s), but strong own diff (-0.03 s, z -3)
    tied = _cand("movement.avg_powerslide_duration", 0.11, own_mean=0.14, own_sd=0.01,
                 band_median=0.11, band_spread=0.02)
    # Non-zero shown band diff (+100, z 1.0): preferred ahead of the band-tied stat
    nonzero_band = _cand("boost.amount_stolen", 700.0, band_median=600.0, band_spread=100.0)
    assert [c.key for c in highlights.pick_highlights([tied, nonzero_band], 2)] == [
        "boost.amount_stolen", "movement.avg_powerslide_duration"
    ]
    assert [c.key for c in highlights.pick_highlights([tied], 1)] == ["movement.avg_powerslide_duration"]
    # Shown diff is 0 against every available baseline (own_diff is None, band rounds to 0.11 s vs 0.11 s): skipped
    band_zero_only = _cand("movement.avg_powerslide_duration", 0.114, band_median=0.110, band_spread=0.002)
    assert highlights.pick_highlights([band_zero_only], 3) == []
    # Both own and band round to 0 shown diff even with high raw z: skipped
    both_zero = _cand("movement.avg_powerslide_duration", 0.114, own_mean=0.111, own_sd=0.001,
                      band_median=0.110, band_spread=0.002)
    assert highlights.pick_highlights([both_zero], 3) == []


def test_pick_own_sd_zero_and_bad_numbers():
    flat = _cand("boost.bcpm", 401.0, own_mean=400.0, own_sd=0.0)  # no spread, a difference: the cap
    assert flat.own_z is None
    other = _cand(SPEED, 1530.0, own_mean=1500.0, own_sd=10.0)  # z 3
    assert [c.key for c in highlights.pick_highlights([other, flat], 2)] == ["boost.bcpm", SPEED]
    same = _cand("boost.bcpm", 400.0, own_mean=400.0, own_sd=0.0)
    assert highlights.pick_highlights([same], 3) == []
    nan = dataclasses.replace(other, key=BEHIND, own_diff=float("nan"), own_z=float("nan"))
    inf = dataclasses.replace(other, key="boost.amount_stolen", own_z=float("inf"))  # the cap, not dropped
    got = highlights.pick_highlights([nan, inf, other], 3)
    assert [c.key for c in got] == ["boost.amount_stolen", SPEED]


@pytest.mark.parametrize("limit", [True, False, -1, None, 2.0, "3"])
def test_pick_bad_limit_gives_nothing(limit):
    assert highlights.pick_highlights(list(SET), limit) == []


def test_pick_duplicate_keys_keep_the_first():
    a = _cand("boost.bcpm", 420.0, own_mean=400.0, own_sd=10.0)  # z 2
    b = _cand(SPEED, 1520.0, own_mean=1500.0, own_sd=10.0)  # z 2
    dup = dataclasses.replace(a, value=480.0, own_diff=80.0, own_z=8.0)
    got = highlights.pick_highlights([a, b, dup], 3)
    assert [c.key for c in got] == ["boost.bcpm", SPEED] and got[0] is a  # equal strength: key order
    bigger = _cand("boost.amount_stolen", 430.0, own_mean=400.0, own_sd=10.0)  # z 3
    assert highlights.pick_highlights([a, bigger], 1)[0].key == "boost.amount_stolen"


def test_pick_puts_a_far_larger_normalised_difference_first():
    big = _cand(BEHIND, 40.0, own_mean=60.0, own_sd=4.0, band_median=60.0, band_spread=10.0)  # z -5
    tiny = _cand("movement.percent_supersonic_speed", 13.6, own_mean=12.0, own_sd=3.0)  # z 0.53
    for given in ([big, tiny], [tiny, big]):
        got = highlights.pick_highlights(given, 2)
        assert [c.key for c in got] == [BEHIND, "movement.percent_supersonic_speed"]


# ---------------------------------------------------------------- the first debrief of a new game


# ---------------------------------------------------------------- one measure, one highlight

def test_pick_takes_one_key_of_a_measure():
    """Owner sheet: "Average speed, % of supersonic" and "Average speed" were two of the three tiles. Of
    the keys of one measure only the strongest is taken; the next measure fills the slot."""
    speed_pct = _cand("movement.avg_speed_percentage", 70.0, own_mean=50.0, own_sd=4.0)  # z 5: cap
    speed = _cand(SPEED, 1800.0, own_mean=1500.0, own_sd=60.0)  # z 5: cap
    behind = _cand(BEHIND, 40.0, own_mean=60.0, own_sd=10.0)  # z -2
    zero = _cand("boost.percent_zero_boost", 20.0, own_mean=12.0, own_sd=8.0)  # z 1
    for given in ([speed_pct, speed, behind, zero], [zero, behind, speed, speed_pct]):
        got = [c.key for c in highlights.pick_highlights(given, 3)]
        assert got == [SPEED, BEHIND, "boost.percent_zero_boost"], got  # equal strength: key order
    # time and share of one state are one measure too
    t = _cand("movement.time_supersonic_speed", 90.0, own_mean=40.0, own_sd=10.0)  # z 5
    p = _cand("movement.percent_supersonic_speed", 30.0, own_mean=12.0, own_sd=3.0)  # z 6
    assert [c.key for c in highlights.pick_highlights([t, p, behind], 3)] == \
        ["movement.percent_supersonic_speed", BEHIND]


def test_measure_groups_hold_shown_keys_and_every_time_percent_pair():
    # The groups hold registry keys (SHOWN less HIDDEN and the play time); a highlight names its kept keys only
    shown = (stat_list.SHOWN - stat_list.HIDDEN) - {stat_list.PLAY}
    seen: set[str] = set()
    for group in highlights.SAME_MEASURE:
        assert len(group) >= 2 and group <= shown, sorted(group - shown)
        assert not group & seen, sorted(group & seen)  # a key is in one group only
        seen |= group
        for k in group:
            assert highlights.measure(k) == group
    assert highlights.measure("core.goals") == {"core.goals"}
    assert highlights.measure(SPEED) == {SPEED, "movement.avg_speed_percentage"}
    # every shown time_X with a shown percent_X (one quantity in s and in %) is one measure
    for k in shown:
        group, _, name = k.partition(".")
        if name.startswith("time_") and f"{group}.percent_{name[5:]}" in shown:
            assert highlights.measure(k) == highlights.measure(f"{group}.percent_{name[5:]}") != {k}, k


def test_payload_carries_the_measure_keys(con, monkeypatch, no_band):
    monkeypatch.setattr(highlights, "pick_highlights", keep_all)
    for i in range(6):
        _game(con, i, {KP: 30.0 + i, KD: 1000.0 + i})
    gid = _game(con, 10, {KP: 60.0, KD: 2000.0})
    got = {h["key"]: h for h in highlights.match_highlights(con, _row(con, gid), limit=10)}
    # The measure of the neutral third holds its time twin, a cut key: the payload names the kept keys only
    assert highlights.measure(KP) == {KP, "positioning.time_neutral_third"}
    assert got[KP]["measure_keys"] == [KP]
    assert got[KD]["measure_keys"] == [KD]


# ---------------------------------------------------------------- tiles and rows carry a site key

def test_tile_keys_are_the_site_keys_of_the_tile_columns():
    from backpost import debrief
    metrics = set(matches.INSIGHT_METRICS) | {debrief._METRIC_KEYS.get(k, k) for k in debrief.SHORT_LABELS}
    # The tile columns whose site key is kept (stat_list.KEPT); the others carry no site key
    assert set(matches.TILE_KEYS) == {m for m in stat_list.REPLAY_KEYS if stat_list.REPLAY_KEYS[m] in stat_list.KEPT}
    assert set(matches.TILE_KEYS) <= metrics | set(stat_list.REPLAY_KEYS)
    for metric, key in matches.TILE_KEYS.items():
        assert key == stat_list.REPLAY_KEYS[metric] and key in highlights.shown_keys(), metric


def test_rows_cards_and_insight_tiles_carry_the_site_key(con, no_band):
    """Owner sheet and Home: the tile "Behind ball" and the highlight "Percent behind the ball" both
    showed; the surfaces now match a tile by its site key, so every tile and row carries one."""
    from backpost import debrief
    for i in range(6):
        _game(con, i, {KP: 40.0 + i})
    gid = _game(con, 10, {KP: 70.0})
    con.execute("UPDATE games SET percent_behind_ball = 70.0, shots = 3, score = 400, saves = 1, "
                "percent_supersonic_speed = 12.0, percent_zero_boost = 9.0, avg_speed = 1500.0 WHERE id = ?", (gid,))
    con.commit()
    data = debrief.build(con, gid, frames=False)
    assert data["rows"] == []  # the five "This game" rows left the sheet; Home keeps its cards
    assert data["highlights"] and data["highlights"][0]["key"] == KP  # a kept stat
    model = debrief.game_model(con, gid, frames=False)
    assert model["rows"] == []
    rows = {r["key"]: r["site_key"] for r in debrief.this_game_rows(con, _row(con, gid), None)}
    # A row carries the site key of a kept stat only (matches.TILE_KEYS); the rows of cut stats carry None
    assert rows == {"shots": None, "score": None, "saves": None,
                    "percent_behind_ball": None, "percent_supersonic": "movement.percent_supersonic_speed"}
    assert [c["site_key"] for c in model["stat_cards"]] == list(rows.values())  # the Home cards keep the rows' keys
    tiles = matches.home_insights(con, _row(con, gid))["stats"]
    assert [t["metric"] for t in tiles] == ["percent_supersonic_speed"]  # the kept tile columns only
    assert tiles and all(t["key"] == matches.TILE_KEYS[t["metric"]] for t in tiles)


# ---------------------------------------------------------------- value, own mean, band: one scale

def test_value_own_mean_and_band_read_one_source_and_scale(con, monkeypatch, tmp_path):
    """The match value, the own mean and the band median must all use the same scale (0-100 boost units) so a
    highlight compares like with like: the match value and the own values come from the one reader
    (stat_list.owner_match_values: the parser's per-game total in the site's 0-100 boost units) and the band median is
    the site's per-game value as stored."""
    key = "boost.amount_stolen"  # a kept stat of the boost 0-255 to 0-100 pair
    monkeypatch.setattr(rank_benchmarks, "current_band", lambda con, pl, player_id=None: "champion")
    path = tmp_path / "band.json"
    path.write_text(json.dumps({"playlists": {"13": {"champion": {"n_replays": 200, "stats": {
        key: {"median": 49.0, "p25": 10.0, "p75": 92.25, "n": 40}}}}}}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    raws = [10.0, 20.0, 30.0, 40.0, 50.0, 60.0]
    for i, raw in enumerate(raws):
        _game(con, i, {KP: 50.0}, extra={"subtr": {"boost.amount_stolen": raw}})
    gid = _game(con, 10, {KP: 50.0}, extra={"subtr": {"boost.amount_stolen": 394.0}})
    c = _by_key(highlights.candidates(con, _row(con, gid)))[key]
    assert c.value == pytest.approx(394.0 * stat_list.BOOST)
    assert c.own_mean == pytest.approx(sum(raws) / len(raws) * stat_list.BOOST)
    assert c.band_median == 49.0
    mk = stats_store.match_key_for_game(con, gid)
    assert c.value == pytest.approx(stat_list.owner_match_values(con, {mk})[mk][key])


# --- highlights ui ---
# The coach leaves the UI; every surface is driven by stats. One shared component
# (ui/src/surfaces/Highlight.tsx: line, tile, empty) draws the stat highlights on the pill, the sheet, Home, Session and
# the match view; the Settings "Coach voice" row leaves. tools/ui_highlights.mjs runs the built bundles in a real
# browser engine. The scans of ui/src for coach words and removed payload fields left; the pages, the sheet and
# the pill as drawn are read instead (test_highlights_slow.py: no coach word shown, no removed field shown when the
# engine fills it, the judgement colours on the differences only).

# ---------------------------------------------------------------- engine hunk: Session rows carry highlights
def test_session_cards_carry_the_match_highlights(tmp_path, monkeypatch):
    from backpost import app, db, highlights, matches, rank_benchmarks, site_stats, stats_store
    from backpost.metrics import METRICS
    monkeypatch.setattr(rank_benchmarks, "current_band", lambda con, pl, player_id=None: "champion")
    con = db.connect(tmp_path / "backpost.db")
    try:
        start = datetime(2026, 10, 1, 12, 0, 0)
        ids = []
        for i in range(7):
            row = {m: 1.0 for m in METRICS}
            at = (start + timedelta(hours=i)).strftime("%Y-%m-%d %H-%M-%S")
            row.update(path=f"g-{i}.replay", player_id="Epic:me", played_at=at, game_key=f"G-{i}",
                       playlist_id=13, team_size=3, duration_s=300.0, won=1, own_score=2, opp_score=1, active_seconds=290.0)
            ids.append(db.insert_game(con, row))
            # Highlights read the owner's site_aligned rows
            stats_store.write_stats(con, f"G-{i}", [{"player": "Epic:me", "key": "positioning.percent_neutral_third",
                                                     "value": 40.0 + i if i < 6 else 70.0, "is_owner": True}],
                                    site_stats.SOURCE, "t", played_at=at)
        utc = timezone.utc
        cur = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES (?, ?, 'ready', ?)",
                          ((start + timedelta(hours=5, minutes=30)).replace(tzinfo=utc).isoformat(),
                           (start + timedelta(hours=7)).replace(tzinfo=utc).isoformat(),
                           (start + timedelta(hours=5)).replace(tzinfo=utc).isoformat()))
        con.commit()
        detail = app.session_detail(con, cur.lastrowid, tmp_path / "reports")
        cards = [c for c in detail["cards"] if c["replay"]]
        assert cards, detail
        cols = [c[1] for c in con.execute("PRAGMA table_info(games)")]
        for card in cards:
            game = dict(zip(cols, con.execute("SELECT * FROM games WHERE id = ?", (card["game_id"],)).fetchone()))
            assert card["highlights"] == matches.stat_highlights(con, game)
        last = next(c for c in cards if c["game_id"] == ids[-1])
        assert last["highlights"] and last["highlights"][0]["key"] == "positioning.percent_neutral_third"
        assert len(last["highlights"]) <= highlights.LIMIT
    finally:
        con.close()
