"""Tests of the Progress page: history, charts, hover, last-10 trend."""
import json
from datetime import timedelta
import re
from pathlib import Path
import pytest
from rulings import CHEVRON_CHARS
from backpost import brand, db, progress
import helpers_progress_page as hist
from helpers_node_ts import run_ts


# --- progress history ---
# Progress is the history of every match of a playlist, not only of live Rocket League runs.
#
# Engine checks over tests/helpers_progress_page.py's multi-month database (no rl_sessions row at all) and two
# regressions: goal-against tags "0 of 0" as top leaks,
# and "±0 MMR, 1,120 to 1,120" from one MMR reading.
def test_empty_below_five_games(tmp_path):
    from backpost import db as rdb
    con = rdb.connect(tmp_path / brand.DB_NAME)
    for i in range(3):
        rdb.insert_game(con, {"path": f"g{i}.replay", "player_id": "Epic:me", "played_at": f"2026-11-0{i + 1} 20-00-00",
                              "playlist_id": 11, "team_size": 2, "won": 1, "percent_supersonic_speed": 10.0})
    con.commit()
    p = progress.progress(con, "2v2", "all", now=hist.NOW)
    assert (p["empty"], p["need"], p["total_games"]) == (True, 2, 3)
    assert set(p) == set(progress.empty("2v2", "90d")), "the no-database answer has another shape"
    q = progress.progress(con, "3v3", "all", now=hist.NOW)
    assert (q["empty"], q["need"], q["games"], q["rank"]["value"]) == (True, 5, 0, None)
    con.close()


def test_api_answers_the_page(tmp_path):
    """The bridge (app.Api.progress over the data root's backpost.db) answers the engine's shape; no database, the
    empty answer."""
    from types import SimpleNamespace
    from backpost import app
    root = tmp_path / "root"
    (root / "reports").mkdir(parents=True)
    (root / "config.yaml").write_text("player_ids: ['Epic:me']\n", encoding="utf-8")
    api = app.Api(SimpleNamespace(), root / "reports", root / "config.yaml")
    none = api.progress("3v3", "all")
    assert none["empty"] is True and none["range"] == "all" and none["playlist"] == "3v3"
    hist.build(root / brand.DB_NAME)
    p = api.progress("2v2", "all")
    # The Api adds the band position to the engine's shape; "Your highest" (records) left
    assert set(p) == set(progress.empty("2v2", "all")) | {"band_position"}
    assert p["empty"] is False and p["games"] > 0


def test_progress_counts_a_new_session_only_after_more_than_two_hours():
    """A break of exactly two hours still belongs to the same play session."""
    first = hist.NOW - timedelta(hours=5)
    second = first + timedelta(hours=2)
    rows = [{"when": first}, {"when": second}]
    assert progress._sessions(rows) == 1
    rows.append({"when": second + timedelta(hours=2, seconds=1)})
    assert progress._sessions(rows) == 2


def test_page_stays_up_when_a_band_read_raises(tmp_path, monkeypatch, capsys):
    """One bad band row made stat_list.band_baseline raise, and the raise replaced the whole
    Progress page. Now the page still returns its games and rank, the stat trend shows with no band, and
    the trend read logs one warning line."""
    from backpost import stat_list
    hist.build(tmp_path / brand.DB_NAME)
    con = db.connect(tmp_path / brand.DB_NAME)
    good = progress.progress(con, "2v2", "90d", now=hist.NOW)
    capsys.readouterr()

    def bad_row(*_a, **_k):
        raise ValueError("could not convert string to float: 'n/a'")

    monkeypatch.setattr(stat_list, "band_baseline", bad_row)
    p = progress.progress(con, "2v2", "90d", now=hist.NOW)
    assert p["ok"] is True and p["games"] == good["games"] and p["rank"] == good["rank"]
    trend = progress.stat_trend(con, "2v2", "90d", "movement.percent_supersonic_speed", now=hist.NOW)
    assert trend["ok"] is True and trend["n"] > 0 and trend["bands"] is None
    out = capsys.readouterr().out
    assert "progress: warning band read for the stat trend: ValueError: could not convert" in out, out
    con.close()


# --- progress setup surfaces ---
# The Progress page and the Setup page are two React surfaces.
#
# The pins on the page, the controller and the surface sources left; the two pages as drawn are checked in
# test_progress_page_slow.py (tests/ui_render.py over the states of ui/smoke/progress-setup.fixtures.json). The checks here read
# the smoke fixtures (data) and run gameLabel.ts in node.
REPO = Path(__file__).resolve().parents[1]


def read(path):
    data = path.read_bytes()
    assert b"\r" not in data, f"{path.relative_to(REPO)} has CR line endings"
    return data.decode("utf-8")


def spec():
    return json.loads(read(REPO / "ui" / "smoke" / "progress-setup.fixtures.json"))


def test_progress_uses_ranked_playlist_labels():
    labels = run_ts("gameLabel.ts", """
        out(['2v2', '3v3'].map(mode => m.gameLabel({playlist_id: m.RANKED_PLAYLIST_ID[mode] ?? null, mode}) || mode));
    """)
    assert labels == ["Ranked 2v2", "Ranked 3v3"]


def test_game_index_matches_the_engine_thinning():
    sizes = [1, 5, 399, 400, 401, 799, 800, 1000, 1234, 4321, 10000]
    cases = [[min(n, progress.MAX_POINTS), n] for n in sizes] + [[5, None], [400, None], [400, 300], [3, 900]]
    # points kept beside the even pick: it drops 0, 2 and 701, and holds 1,233 already
    peaks = [([2, 701], 402), ([0, 1233], 401)]
    cases += [[kept, 1234, keep] for keep, kept in peaks]
    got = run_ts("surfaces/progressThin.ts", f"out({json.dumps(cases)}.map(c => m.fullIndex(...c)));")
    for (keep, kept), idx in zip(peaks, got[-len(peaks):], strict=True):
        assert idx == progress._thin(list(range(1234)), keep=keep) and len(idx) == kept and set(keep) <= set(idx), keep
    got = got[:-len(peaks)]
    for n, idx in zip(sizes, got[:len(sizes)], strict=True):
        assert idx == progress._thin(list(range(n))), f"the page names the wrong game of a series of {n}"
    # 400 points of a series of 1,234: the oldest kept point is game 4 (index 3), the newest game 1,234
    assert got[sizes.index(1234)][0] == 3 and got[sizes.index(1234)][-1] == 1233
    # an answer without the count, or a count that does not fit, names the drawn points
    assert got[len(sizes):] == [
        list(range(5)), list(range(400)), list(range(400)), list(range(3))]


@pytest.mark.parametrize("n", [401, 500, 1300])
def test_a_long_stat_trend_draws_each_mean_and_its_peak(tmp_path, monkeypatch, n):
    """More games than the chart draws: each drawn point from the tenth game on has its own 10-game mean, the line's
    highest and lowest mean stay, and the page names each drawn point by its true game."""
    key = "core.score"
    start = hist.NOW - timedelta(hours=n)
    every = [{"when": start + timedelta(hours=i), "won": i % 2 == 0, "game_id": i, "key": f"g{i}"} for i in range(n)]
    values = [300.0 + (i * 37) % 90 + (400 if 200 <= i < 210 else 0) - (250 if 310 <= i < 320 else 0) for i in range(n)]
    by_match = {r["key"]: {key: v} for r, v in zip(every, values, strict=True)}
    monkeypatch.setattr(progress, "_playlist_data", lambda con, pid: (None, [], [], every, by_match))
    con = db.connect(tmp_path / brand.DB_NAME)
    got = progress.stat_trend(con, "2v2", "all", key, now=hist.NOW)
    con.close()
    means = {i: round(sum(values[i - 9:i + 1]) / 10, 2) for i in range(9, n)}
    game = {int(r["when"].timestamp() * 1000): i for i, r in enumerate(every)}
    drawn = [game[t] for t, _, _, _ in got["points"]]
    assert [gid for _, _, _, gid in got["points"]] == drawn
    assert progress.MAX_POINTS <= len(drawn) <= progress.MAX_POINTS + 2 and drawn[-1] == n - 1
    assert [(game[t], v) for t, v in got["rolling"]] == [(i, means[i]) for i in drawn if i >= 9]
    line = [v for _, v in got["rolling"]]
    assert (min(line), max(line)) == (min(means.values()), max(means.values()))
    named = run_ts("surfaces/progressThin.ts", f"out(m.fullIndex({len(drawn)}, {got['n']}, {json.dumps(got['keep'])}));")
    assert named == drawn


def test_two_games_at_the_same_time_each_draw_their_own_mean(tmp_path, monkeypatch):
    """An imported match can hold the same time as another one: each drawn game keeps its own 10-game mean."""
    key = "core.score"
    when = [hist.NOW - timedelta(hours=22 - i) for i in range(22)]
    when[15] = when[14]
    every = [{"when": t, "won": True, "game_id": i, "key": f"g{i}"} for i, t in enumerate(when)]
    by_match = {f"g{i}": {key: 100.0 * i} for i in range(22)}
    monkeypatch.setattr(progress, "_playlist_data", lambda con, pid: (None, [], [], every, by_match))
    con = db.connect(tmp_path / brand.DB_NAME)
    got = progress.stat_trend(con, "2v2", "all", key, now=hist.NOW)
    con.close()
    means = run_ts("surfaces/progressThin.ts",
                   f"out(m.alignedMeans({len(got['points'])}, {json.dumps(got['rolling'])}));")
    # each game scores 100 more than the one before it: the mean of ten is the game's own score less 450
    assert means == [None] * 9 + [100.0 * i - 450 for i in range(9, 22)]


def test_a_long_rank_and_win_rate_line_keep_their_highest_and_lowest_point():
    start = hist.NOW.astimezone() - timedelta(hours=1300)
    mmr = [1000 + i % 5 for i in range(1300)]
    mmr[702], mmr[902] = 1400, 700  # one reading each, both between two points of the even pick
    readings = [(start + timedelta(hours=i), v, None) for i, v in enumerate(mmr)]
    series = [v for _, v in progress._rank(11, readings, None, hist.NOW)["series"]]
    assert len(series) == progress.MAX_POINTS + 2 and (max(series), min(series)) == (1400, 700)
    # Games 698 to 737 are 40 wins and 899 to 938 are 40 losses, with the other result on each side: one point of the
    # line reads 100 % and one 0 %, both between two points of the even pick
    won = [698 <= i < 738 or i == 939 or (i % 2 == 0 and i != 738 and not 899 <= i < 939) for i in range(1300)]
    every = [{"when": start + timedelta(hours=i), "won": w} for i, w in enumerate(won)]
    record = progress._record(every, every, 0, 0)
    game = {int(r["when"].timestamp() * 1000): i for i, r in enumerate(every)}
    ends = [(v, game[t]) for v, t in zip(record["rolling"], record["rolling_at"], strict=True) if v in (100.0, 0.0)]
    assert ends == [(100.0, 737), (0.0, 938)]


MMR_LINES = [[1270, 1425], [1325, 1390], [1215, 1460], [1300, 1300], [2034, 800]]


@pytest.fixture(scope="module")
def scales():
    lines = [[455, 470, 449, 480, 501], [3.9, 4.6, 5.8, 4.1], [2493, 2310, 3150], [0.2, 0.3, 0.4], [52, 51.5, 53.2]]
    calls = ([["trendScale", [v, False]] for v in lines]
             + [["trendScale", [[*lines[1], 4.6, 7.7], True]], ["trendScale", [[*lines[4], 60, 70], False]],
                ["trendScale", [[46, 72, 10, 20], False]], ["trendScale", [[10, 20, -20, -10], False]],
                ["trendScale", [[], False]],
                ["rateScale", [[30, 45, 80, 55]]], ["rateScale", [[55, 60, 70, 75]]], ["rateScale", [[50, 50]]],
                ["trendScale", [[5, 5, 5], False]], ["trendScale", [[99, 100], True]],
                ["tickDigits", [[0, 2.5, 5]]], ["tickDigits", [[1200, 1300]]]])
    values = run_ts("surfaces/progressScale.ts", """
const {readingTicks} = m;
const day = (d, h) => new Date(2026, 10, d, h).getTime();
// 3 readings over 3 weeks, then 40 readings a day for 4 days: one step of 10 px per reading
const times = [day(1, 20), day(8, 20), day(15, 20)];
for (const d of [20, 21, 22, 23]) for (let i = 0; i < 40; i++) times.push(day(d, 8) + i * 600000);
const x = i => i * 10;
const ticks = readingTicks(times, x, 120);
const one = readingTicks([day(5, 10), day(5, 11), day(5, 12)], x, 120);
// one reading a day for 345 days, 20 Dec 2025 to 29 Nov 2026: a month is wider than the room of a label
const year = Array.from({length: 345}, (_, i) => new Date(2025, 11, 20 + i, 20).getTime());
const month = t => `${new Date(t).getMonth() + 1}/${new Date(t).getFullYear()}`;
const months = readingTicks(year, x, 120, month).map(i => [i, month(year[i])]);
out({dates: {ticks, months, days: ticks.map(i => new Date(times[i]).getDate()), one, none: readingTicks([], x, 1)},
     mmr: %s.map(v => m.mmrScale(v)), charts: %s.map(([name, args]) => m[name](...args))});
""" % (json.dumps(MMR_LINES), json.dumps(calls)))
    return lines, values


def test_mmr_scale_rounded_ticks_hold_every_reading(scales):
    got = scales[1]["mmr"]
    assert got[0] == {"lo": 1250, "hi": 1450, "ticks": [1250, 1300, 1350, 1400, 1450]}
    assert got[1] == {"lo": 1320, "hi": 1400, "ticks": [1320, 1340, 1360, 1380, 1400]}
    for (lo_v, hi_v), s in zip(MMR_LINES, got, strict=True):
        step = s["ticks"][1] - s["ticks"][0]
        assert 3 <= len(s["ticks"]) <= 5 and all(b - a == step for a, b in zip(s["ticks"], s["ticks"][1:])), s
        assert all(t % step == 0 for t in s["ticks"]), s
        assert s["lo"] < min(lo_v, hi_v) and max(lo_v, hi_v) < s["hi"], s


def _round_ticks(s):
    """The scale's ticks are one step apart, the step a 1, 2, 2.5 or 5 times a power of ten, 2 to 5 ticks."""
    import math
    ticks = s["ticks"]
    step = ticks[1] - ticks[0]
    mant = step / 10 ** math.floor(math.log10(step))
    assert 2 <= len(ticks) <= 5 and any(abs(mant - m) < 1e-6 for m in (1, 2, 2.5, 5)), s
    assert all(abs((b - a) - step) < 1e-6 for a, b in zip(ticks, ticks[1:])), s
    assert all(abs(t / step - round(t / step)) < 1e-6 for t in ticks), s
    assert (s["lo"], s["hi"]) == (ticks[0], ticks[-1]), s


def test_every_chart_scale_is_round_and_holds_its_line(scales):
    lines, values = scales
    got = values["charts"]
    for v, s in zip(lines, got[:5]):
        _round_ticks(s)
        assert s["lo"] <= min(v) and max(v) <= s["hi"], (v, s)
    assert got[3]["lo"] >= 0, got[3]  # never below 0 when no value is
    with_near, with_above, with_under, with_neg, empty = got[5:10]
    for s in (with_near, with_above, with_under, with_neg):
        _round_ticks(s)
    assert with_near["lo"] <= 3.9 and 7.7 <= with_near["hi"] <= 100, with_near
    assert with_above["lo"] <= 51.5 and with_above["hi"] >= 70, with_above
    assert with_under["ticks"] == [0, 20, 40, 60, 80], with_under
    assert with_neg["lo"] <= -20 and with_neg["hi"] >= 20, with_neg  # negative band is not floored at 0
    assert empty == {"lo": 0, "hi": 1, "ticks": [0, 1]}, empty
    # Win rate: fitted to the line with 50 % always inside, steps 5, 10, 20, 25, 50, within 0 to 100
    for s in got[10:13]:
        _round_ticks(s)
        step = s["ticks"][1] - s["ticks"][0]
        assert s["lo"] <= 50 <= s["hi"] and 0 <= s["lo"] and s["hi"] <= 100 and step in (5, 10, 20, 25, 50), s
    assert got[10]["lo"] <= 30 and got[10]["hi"] >= 80, got[10]
    flat, top = got[13], got[14]
    assert flat["lo"] < 5 < flat["hi"] and flat["hi"] - flat["lo"] >= 1, flat
    assert top["hi"] == 100 and top["lo"] <= 99, top
    assert got[15:] == [1, 0]  # a 2.5 step labels one decimal, a 100 step none


def _results_fixture():
    return json.loads((REPO / "tests" / "fixtures" / hist.SAMPLE_RESULTS).read_text(encoding="utf-8"))


def test_win_rate_steps_five_points_at_most_over_a_long_results_history():
    """Over a long made-up order of wins and losses (tests/fixtures/progress_sample_results.json, both playlists, every
    range) no two neighbour points of the Win rate line differ by more than 5 points, and the answer names its window
    (the card's caption): 20 games, 40 for a range of more than 150 games (2.5
    points a step). The line is the rate of the last `window` games at each game: recomputed here."""
    from datetime import datetime, timedelta
    start = datetime(2026, 1, 1).astimezone()
    windows = set()
    for playlist, won in _results_fixture().items():
        assert len(won) >= 2 * progress.WIN_ROLL, (playlist, len(won))
        every = [{"when": start + timedelta(hours=i), "won": bool(w), "game_id": i} for i, w in enumerate(won)]
        for rows in (every, every[-151:], every[-150:], every[-90:], every[-20:]):
            record = progress._record(every, rows, 0, 0)
            line = record["rolling"]
            size = 40 if len(rows) > 150 else 20
            windows.add(size)
            # a long history: the line starts once the window holds `size` games
            at = [i for i in range(len(won) - len(rows), len(won)) if i >= size - 1]
            assert record["window"] == size and len(line) == len(at) == record["rolling_n"], (playlist, len(rows))
            assert max(abs(b - a) for a, b in zip(line, line[1:])) <= 100 / size, (playlist, len(rows))
            assert line == [round(100 * sum(won[i - size + 1:i + 1]) / size, 1) for i in at], (playlist, len(rows))
            assert record["rolling_at"] == [int(every[i]["when"].timestamp() * 1000) for i in at]
    assert windows == {20, 40}, windows


def test_win_rate_window_is_40_games_over_150_games_in_the_range():
    """A range of 150 games takes a
    window of 20 games, 151 games take 40; the answer names the window for the caption ("line: last 40 games"); a step
    of the 40-game line is a half point of 5, and a point is the exact rate (21 wins of 40 is 52.5, not 53)."""
    from datetime import datetime, timedelta
    start = datetime(2026, 1, 1).astimezone()
    won = [i % 3 != 0 or i % 7 == 0 for i in range(260)]
    every = [{"when": start + timedelta(hours=i), "won": w, "game_id": i} for i, w in enumerate(won)]
    assert (progress.win_window(150), progress.win_window(151)) == (20, 40)
    at150, at151 = progress._record(every, every[-150:], 0, 0), progress._record(every, every[-151:], 0, 0)
    assert (at150["window"], at151["window"]) == (20, 40)
    assert at151["rolling"] == [round(100 * sum(won[i - 39:i + 1]) / 40, 1) for i in range(260 - 151, 260)]
    assert max(abs(b - a) for a, b in zip(at151["rolling"], at151["rolling"][1:])) == 2.5
    half = progress._record(every[:40], every[:40], 0, 0)  # 40 games: window 20, the first point at game 20
    assert half["window"] == 20 and half["rolling_n"] == 21
    odd = [{"when": start + timedelta(hours=i), "won": i < 21, "game_id": i} for i in range(160)]
    assert progress._record(odd, odd, 0, 0)["rolling"][0] == 52.5  # games 1 to 40: 21 wins
    assert progress.empty("2v2", "90d")["record"]["window"] == 20


def _spearman(xs, ys):
    """An independent Spearman (average ranks for ties) for the better-side check."""
    def ranks(v):
        order = sorted(range(len(v)), key=lambda i: v[i])
        r = [0.0] * len(v)
        for i in order:
            same = [j for j in order if v[j] == v[i]]
            r[i] = sum(order.index(j) for j in same) / len(same)
        return r
    a, b = ranks(xs), ranks(ys)
    ma, mb = sum(a) / len(a), sum(b) / len(b)
    num = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    den = (sum((x - ma) ** 2 for x in a) * sum((y - mb) ** 2 for y in b)) ** 0.5
    return num / den if den else 0.0


def test_better_side_of_every_stat_is_computed_again_from_the_medians_file():
    """Green on the better side of the band, red on the worse: the better side of each of
    the 69 stats, per playlist, from the shipped medians file: the three fixed-core stats (goals, assists, shooting %)
    are always 'higher'; the rest use Spearman correlation >= 0.8 and SSL-to-Bronze span >= 0.5 middle halves of one
    sign, with whole-number medians at most 1 apart having none."""
    from backpost import rank_benchmarks, stat_list
    data = json.loads(stat_list.BASELINE_FILE.read_text(encoding="utf-8"))
    keys = stat_list.listed_keys()
    assert len(keys) == 69
    fixed_higher = {"core.goals", "core.assists", "core.shooting_percentage"}
    for pid in (11, 13):
        cells = data["playlists"][str(pid)]
        want = {}
        for key in keys:
            if key in fixed_higher:
                want[key] = "higher"
                continue
            ladder = [cells[b]["stats"][key] for b in rank_benchmarks.BAND_ORDER]
            med = [c["median"] for c in ladder]
            widths = sorted(c["p75"] - c["p25"] for c in ladder)
            span = (med[-1] - med[0]) / ((widths[3] + widths[4]) / 2)
            rho = _spearman(list(range(8)), med)
            coarse = all(float(m).is_integer() for m in med) and abs(med[-1] - med[0]) <= 1
            want[key] = None if coarse else "higher" if rho >= 0.8 and span >= 0.5 else "lower" if rho <= -0.8 and span <= -0.5 else None
        assert {k: stat_list.better_side(pid, k) for k in stat_list.listed_keys()} == want, pid
    # against sense (owner list): speed and supersonic time rise with the rank, slow speed falls; time at zero boost
    # and demolitions taken have no side; fixed core, score and shots are higher in both playlists; behind the ball
    # rises in 2v2
    two = {k: stat_list.better_side(11, k) for k in stat_list.listed_keys()}
    three = {k: stat_list.better_side(13, k) for k in stat_list.listed_keys()}
    for sides in (two, three):
        assert sides["movement.avg_speed"] == sides["movement.time_supersonic_speed"] == "higher"
        assert sides["movement.percent_slow_speed"] == "lower"
        assert sides["boost.percent_zero_boost"] is None and sides["demo.taken"] is None
        assert sides["core.goals"] == sides["core.assists"] == sides["core.shooting_percentage"] == "higher"
        assert sides["core.score"] == sides["core.shots"] == "higher"
    assert two["positioning.percent_behind_ball"] == "higher" and two["core.saves"] == "higher"
    assert stat_list.better_side(11, "no.such_stat") is None


def test_quick_buttons_are_the_top_of_the_ssl_ranking():
    """E1: KEPT is in exact ssl_ranking() order of the 13 kept stats; quick_keys() returns the first five of KEPT."""
    from backpost import rank_benchmarks, stat_list
    data = json.loads(stat_list.BASELINE_FILE.read_text(encoding="utf-8"))
    scores = []
    for key in stat_list.listed_keys():
        group, _, name = key.partition(".")
        if key == "movement.avg_speed_percentage" or (name.startswith("time_") and f"{group}.percent_{name[5:]}" in stat_list.SHOWN):
            continue
        per = []
        for pid in ("11", "13"):
            cells = data["playlists"][pid]
            top = cells["ssl"]["stats"][key]["median"]
            per.append(sum(abs(top - cells[b]["stats"][key]["median"]) / (cells[b]["stats"][key]["p75"] - cells[b]["stats"][key]["p25"])
                           for b in rank_benchmarks.BAND_ORDER[:-1]) / 7)
        scores.append((-sum(per) / 2, key))
    want_kept = [k for _, k in sorted(scores) if k in stat_list.KEPT_SET]
    assert list(stat_list.KEPT) == want_kept
    assert [k for k, _ in stat_list.ssl_ranking() if k in stat_list.KEPT_SET] == list(stat_list.KEPT)
    assert stat_list.quick_keys() == list(stat_list.KEPT[:5]) == [
        "movement.percent_supersonic_speed", "movement.percent_high_air", "movement.count_powerslide",
        "movement.percent_low_air", "boost.count_stolen_small"]


def test_the_picker_lists_the_quick_buttons_and_every_stat(tmp_path):
    """The stat list of the page's playlist (Api.progress_stats) leads with the quick buttons the owner's rows hold."""
    from backpost import stat_list
    hist.build(tmp_path / brand.DB_NAME)
    con = db.connect(tmp_path / brand.DB_NAME)
    got = stat_list.owner_stat_keys(con, "2v2")
    # E1: the quick buttons are the first five of KEPT; the picker lists all 13 kept stats in rows
    assert got["default"] == [k for k in stat_list.quick_keys() if k in got["stats"]] == list(stat_list.KEPT[:5])
    assert set(got["stats"]) <= set(stat_list.KEPT)
    assert [r["key"] for r in got["rows"]] == list(stat_list.KEPT)
    con.close()


GOALS_AGAINST = "positioning.goals_against_while_last_defender"


def _lists_by_hand(pid, rows, values, own, nxt):
    """Both lists computed again from the values ({match key: {site key: value}}) of the range's games `rows`
    (oldest first): the mean of the last 10 against the 10 before, side by the distance to the compared rank's median
    (`nxt`), the move in own (`own`) middle-half widths, a move under 0.1 width in no list, 20 games at least. The twin
    rule: a stat that repeats another listed stat in another form (a `time_*` stat is its `percent_*` stat times the
    play time; Average speed (% of supersonic) is Average speed over a constant) is in no list. The goals-against stat
    is in no list (product scope). Each list by the size of the move (at 4 decimals), ties by key. Each row: (key,
    now, before, change, base, better side)."""
    from backpost import stat_list
    lists = {"away": [], "toward": []}
    for key in stat_list.listed_keys():
        if key not in stat_list.KEPT:  # The lists hold kept stats only
            continue
        group, _, name = key.partition(".")
        twin = key == "movement.avg_speed_percentage" or (
            name.startswith("time_") and f"{group}.percent_{name[5:]}" in stat_list.SHOWN)
        if twin or key == GOALS_AGAINST or key not in own or key not in nxt:
            continue
        known = [values[r["key"]][key] for r in rows if key in values.get(r["key"], {})]
        if len(known) < 20:
            continue
        now, before = sum(known[-10:]) / 10, sum(known[-20:-10]) / 10
        target, width = nxt[key]["median"], own[key]["p75"] - own[key]["p25"]
        move = (abs(before - target) - abs(now - target)) / width
        if abs(move) >= 0.1:
            side = "toward" if move > 0 else "away"
            change = round(now - before, 4)
            row_better = "higher" if (side == "toward") == (change > 0) else "lower"
            lists[side].append(
                (-abs(round(move, 4)), key, round(now, 4), round(before, 4), change, round(target, 4), row_better))
    return {side: [r[1:] for r in sorted(rs)] for side, rs in lists.items()}


def _moving_by_hand(con, playlist, range_, band=None):
    """Both lists computed again from the stored values of the test owner (against `band` or own Champion II)."""
    from backpost import stat_list
    pid = 11 if playlist == "2v2" else 13
    every = progress._stat_games(con, pid, progress.owner_id(con))
    rows, _ = progress._window(every, range_, hist.NOW.astimezone())
    values = stat_list.owner_match_values(con, [r["key"] for r in every])
    own_cell = stat_list.band_cell(pid, "champion-2", averages=True)
    base_cell = stat_list.band_cell(pid, band or "champion-2", averages=True)
    return _lists_by_hand(pid, rows, values, own_cell, base_cell)


def _rows_of(m):
    return {side: [(r["key"], r["now"], r["before"], r["change"], r["base"], r["better"]) for r in m[side]]
            for side in ("away", "toward")}


def test_the_two_lists_are_computed_again(tmp_path):
    """Each row of the two lists has now, before and the signed change, and its side is decided only
    by the distance to the compared rank's median (own rank by default); a test computes both lists again; a stat with
    fewer than 20 games is in no list; the rows run by the size of the move."""
    hist.build(tmp_path / brand.DB_NAME)
    con = db.connect(tmp_path / brand.DB_NAME)
    for playlist, range_ in (("2v2", "90d"), ("2v2", "all"), ("3v3", "all")):
        m = progress.progress(con, playlist, range_, now=hist.NOW)["moving"]
        assert (m["state"], m["own_label"], m["base_label"], m["top"]) == ("ready", "Champion II", "Champion II", False), m
        assert _rows_of(m) == _moving_by_hand(con, playlist, range_), playlist
        for side in ("away", "toward"):
            assert all((r["move"] > 0) == (side == "toward") for r in m[side])
        assert m["away"] or m["toward"], m
    # a stat with fewer than 20 games in the range is in no list: the supersonic share of the newest game removed
    sonic = "movement.percent_supersonic_speed"
    newest = progress._stat_games(con, 11, hist.OWNER)[-1]["key"]
    before = progress.progress(con, "2v2", "last20", now=hist.NOW)["moving"]
    con.execute("DELETE FROM stat_values WHERE match_key = ? AND stat_key = 'percent_supersonic_speed'", (newest,))
    con.commit()
    after = progress.progress(con, "2v2", "last20", now=hist.NOW)["moving"]
    assert after["state"] == "ready" and sonic not in {r["key"] for side in ("away", "toward") for r in after[side]}
    assert {r["key"] for s in ("away", "toward") for r in after[s]} == {r["key"] for s in ("away", "toward") for r in before[s]} - {sonic}
    # fewer than 20 games with stats in the range: no list, the state says so
    few = progress.progress(con, "2v2", "30d", now=hist.NOW + timedelta(days=20))["moving"]
    assert (few["state"], few["away"], few["toward"]) == ("few", [], []) and 0 < few["games"] < 20, few
    con.close()


def test_no_rank_reading_and_the_top_rank(tmp_path, monkeypatch):
    """No rank reading: the lists answer state "no_rank" (the page draws one line, no section). At the top rank the
    baseline is the own rank's median and the headings name it."""
    from backpost import rank_benchmarks
    hist.build(tmp_path / brand.DB_NAME)
    con = db.connect(tmp_path / brand.DB_NAME)
    con.execute("DELETE FROM mmr")
    con.commit()
    monkeypatch.setattr(rank_benchmarks, "_signed_in_player_id", lambda: None)
    assert progress.progress(con, "2v2", "90d", now=hist.NOW)["moving"]["state"] == "no_rank"
    con.execute("INSERT INTO mmr (playlist, value, entered_at, source, account_id, tier) VALUES (11, 1900, "
                "'2026-11-12T22:00:00+00:00', 'psynet', ?, 22)", (hist.OWNER,))
    con.commit()
    top = progress.progress(con, "2v2", "90d", now=hist.NOW)["moving"]
    assert (top["state"], top["own"], top["base_band"], top["base_label"], top["top"]) == ("ready", "ssl", "ssl", "SSL", True), top
    con.close()


# The lists over every listed stat. Per stat (by its place in the list), the mean of the 10 games before
# and of the last 10 in own middle-half widths from the own rank's median: toward from above, away upward, toward from
# below, away downward, and a move of 0.05 width (under the floor)
SYN_STEPS = ((1.0, 0.2), (0.2, 1.0), (-1.5, -0.5), (-0.3, -0.9), (0.5, 0.45))


def _synthetic(pid=11, games=24):
    """The analysed games (`every`, the range `rows`) and their values (`by_match`) of a made-up owner who holds every
    listed stat in each game; Goals is a whole number in every game (3 before, 1 in the last 10)."""
    from backpost import stat_list
    own = stat_list.band_cell(pid, "champion-2", averages=True)
    every = [{"when": hist.NOW - timedelta(hours=games - i), "won": i % 2 == 0, "game_id": 9000 + i, "key": f"syn-{i}"}
             for i in range(games)]
    by_match = {r["key"]: {} for r in every}
    for n, key in enumerate(stat_list.listed_keys()):
        target, width = float(own[key]["median"]), float(own[key]["p75"]) - float(own[key]["p25"])
        before, now = SYN_STEPS[n % len(SYN_STEPS)]
        for i, r in enumerate(every):
            step = now if i >= games - 10 else before
            # +- 1 % of a width in turn: each window of 10 keeps its mean
            by_match[r["key"]][key] = round(target + (step + (0.01 if i % 2 else -0.01)) * width, 6)
    for i, r in enumerate(every):
        by_match[r["key"]]["core.goals"] = 1.0 if i >= games - 10 else 3.0
        by_match[r["key"]][GOALS_AGAINST] = 0.0 if i >= games - 10 else 4.0
    return every, by_match, own, own


def test_the_lists_over_every_listed_stat(tmp_path):
    """progress.moving over games that hold all 69 listed stats: both lists hold rows and
    equal the recompute (which states the twin rule); only kept stats (stat_list.KEPT) are listed, so Goals (3
    a game before, 1 now), the `time_*` twins and the goals-against stat are in no list, though they moved; a move
    under 0.1 width is in no list; each row carries the stat's better side."""
    from backpost import stat_list
    hist.build(tmp_path / brand.DB_NAME)
    con = db.connect(tmp_path / brand.DB_NAME)
    every, by_match, own, base = _synthetic()
    assert all(len(v) == len(stat_list.listed_keys()) == 69 for v in by_match.values())
    m = progress.moving(con, 11, every, every, by_match)
    assert (m["state"], m["own_label"], m["base_label"], m["games"]) == ("ready", "Champion II", "Champion II", 24), m
    assert _rows_of(m) == _lists_by_hand(11, every, by_match, own, base)
    assert m["away"] and m["toward"], m
    listed = {r["key"]: side for side in ("away", "toward") for r in m[side]}
    assert set(listed) <= set(stat_list.KEPT), sorted(set(listed) - set(stat_list.KEPT))
    assert "core.goals" not in listed and GOALS_AGAINST not in listed and "movement.time_supersonic_speed" not in listed
    assert "movement.avg_speed_percentage" not in listed
    quiet = [k for n, k in enumerate(stat_list.listed_keys()) if n % len(SYN_STEPS) == 4 and k in stat_list.KEPT]
    assert quiet and not set(quiet) & set(listed), quiet
    moved = [k for n, k in enumerate(stat_list.listed_keys()) if n % len(SYN_STEPS) != 4 and k in stat_list.KEPT
             and not stat_list.twin_of(k)]
    assert set(moved) == set(listed), (sorted(moved), sorted(listed))
    assert {r["better"] for side in ("away", "toward") for r in m[side]} <= {"higher", "lower", None}
    con.close()


def test_a_stat_without_its_middle_half_leaves_only_itself(tmp_path, monkeypatch):
    """The shipped file's own cell lacks p25 of one stat and p75 of another (band_cell
    checks only the median): those two stats are in no list; the lists stay, the other rows as they were."""
    from backpost import stat_list
    hist.build(tmp_path / brand.DB_NAME)
    con = db.connect(tmp_path / brand.DB_NAME)
    every, by_match, _, _ = _synthetic()
    whole = progress.moving(con, 11, every, every, by_match)
    real = stat_list.band_cell
    first, second = [r[0] for side in _rows_of(whole).values() for r in side][:2]  # Two listed kept stats
    gone = {first: "p25", second: "p75"}

    def cut(pid, band, path=None, *, averages=False):
        cell = {k: dict(v) for k, v in real(pid, band, path, averages=averages).items()}
        if band == "champion-2":
            for key, part in gone.items():
                cell[key][part] = None if key == first else "n/a"
        return cell

    monkeypatch.setattr(stat_list, "band_cell", cut)
    m = progress.moving(con, 11, every, every, by_match)
    assert m["state"] == "ready", m
    before = _rows_of(whole)
    assert set(gone) <= {r[0] for side in before.values() for r in side}, "both stats were listed before"
    assert _rows_of(m) == {side: [r for r in rows if r[0] not in gone] for side, rows in before.items()}
    con.close()


def test_reading_ticks_few_dates_with_room_between(scales):
    got = scales[1]["dates"]
    ticks = got["ticks"]
    assert ticks[0] == 0 and ticks[-1] == 162, got  # the first and the last reading
    assert all((b - a) * 10 >= 120 for a, b in zip(ticks, ticks[1:])), got
    assert len(set(got["days"])) == len(got["days"]), got
    # 8, 15 and 20 Nov lie too near the first label; the last day is named at the end of the line
    assert got["days"] == [1, 21, 22, 23] and ticks == [0, 43, 83, 162], got
    assert got["one"] == [0] and got["none"] == [], got


def test_a_long_axis_names_no_month_twice(scales):
    """A range of more than 330 days labels its axis by month: each month once, the last one at the last reading."""
    months = scales[1]["dates"]["months"]
    names = [name for _, name in months]
    assert len(set(names)) == len(names) > 2, months
    assert months[0] == [0, "12/2025"] and months[-1] == [344, "11/2026"], months


def test_progress_and_setup_words_keep_raw_errors_and_technical_names_out():
    states = spec()["states"]
    # plain words in every expected text: no chevron, no middle dot, whole percents
    texts = " ".join(str(v) for st in states.values() for blk in [st, st.get("then") or {}, *[s.get("then") or {} for s in st.get("steps") or []]]
                     for v in (blk.get("expect") or {}).values() if v)
    assert not re.search(r"HTTP 403|TAStatsAPI|0 of 0|±0", texts)
    # The "Top X%" line of the Rank card is the one exception to whole percents (its "<" is a sign)
    texts = re.sub(r"Top (< )?\d+(\.\d+)?%", "", texts)
    assert not re.search(rf"[>·{CHEVRON_CHARS}]|\d\.\d+%|-0%", texts), "a fixture expects a chevron, a middle dot or a decimal percent"


# --- the compare row (band filter), the 1v1 playlist and the "Top X%" line ---
def test_band_pick_moves_trend_band_block_and_lists(tmp_path):
    """A picked rank band: the Stat trend's strip, "You and <band>" and the Moving lists all read that band's cell;
    Rank, Win rate, Games and the "Top X%" line never move. The own band, an unknown name and no name are the default
    (the "You" segment clears the pick; no Default segment)."""
    from backpost import stat_list, stat_views
    hist.build(tmp_path / brand.DB_NAME)
    con = db.connect(tmp_path / brand.DB_NAME)
    sample_key = stat_list.KEPT[0]
    base = progress.progress(con, "2v2", "90d", now=hist.NOW)
    assert (base["band"], base["own_band"], base["compare"]) == (None, "champion-2", "champion-2")
    assert base["moving"]["base_band"] == "champion-2" and base["moving"]["base_label"] == "Champion II"
    for band, label in (("bronze", "Bronze"), ("ssl", "SSL"), ("grand-champion", "Grand Champion"), ("champion-1", "Champion I")):
        p = progress.progress(con, "2v2", "90d", now=hist.NOW, band=band)
        assert (p["band"], p["own_band"], p["compare"]) == (band, "champion-2", band)
        for key in ("rank", "record", "activity", "games", "sessions"):
            assert p[key] == base[key], key
        assert p["moving"]["base_band"] == band and p["moving"]["base_label"] == label and p["moving"]["top"] is False
        assert _rows_of(p["moving"]) == _moving_by_hand(con, "2v2", "90d", band=band)
        trend = progress.stat_trend(con, "2v2", "90d", sample_key, now=hist.NOW, band=band)
        assert trend["band"] == band and trend["bands"][0]["rank"] == label, trend["bands"]
        block = stat_views.band_position(con, "2v2", "90d", now=hist.NOW, band=band)
        assert block["band"] == label and block["state"] == "ready", block["band"]
    for same in ("champion-2", None, "nope", 7):
        p = progress.progress(con, "2v2", "90d", now=hist.NOW, band=same)
        assert p["band"] is None and p["moving"] == base["moving"], same
        assert progress.stat_trend(con, "2v2", "90d", sample_key, now=hist.NOW, band=same)["band"] is None
    con.close()


def test_moving_uses_picked_rank_or_own_rank_by_default(tmp_path, monkeypatch):
    """Moving compares with the picked rank, or with none picked the owner's own rank (not the rank above);
    with no rank reading, no pick returns no_rank while an explicit pick still compares with that picked rank."""
    from backpost import rank_benchmarks
    hist.build(tmp_path / brand.DB_NAME)
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        default = progress.progress(con, "2v2", "90d", now=hist.NOW)["moving"]
        assert default["state"] == "ready"
        assert (default["own"], default["base_band"], default["base_label"]) == ("champion-2", "champion-2", "Champion II")
        assert _rows_of(default) == _moving_by_hand(con, "2v2", "90d", band="champion-2")
        picked = progress.progress(con, "2v2", "90d", now=hist.NOW, band="diamond")["moving"]
        assert (picked["state"], picked["base_band"], picked["base_label"]) == ("ready", "diamond", "Diamond")
        assert _rows_of(picked) == _moving_by_hand(con, "2v2", "90d", band="diamond")
        con.execute("DELETE FROM mmr")
        con.commit()
        monkeypatch.setattr(rank_benchmarks, "_signed_in_player_id", lambda: None)
        no_rank = progress.progress(con, "2v2", "90d", now=hist.NOW)["moving"]
        assert no_rank["state"] == "no_rank"
        with_pick = progress.progress(con, "2v2", "90d", now=hist.NOW, band="gold")["moving"]
        assert (with_pick["state"], with_pick["own"], with_pick["base_band"], with_pick["base_label"]) == (
            "ready", None, "gold", "Gold"
        )
    finally:
        con.close()


def test_api_sends_the_band_to_page_trend_and_band_block(tmp_path):
    """The bridge takes the page's band (Api.progress(playlist, range, band), Api.progress_trend(..., band)) and hands
    it to the cards, the band block and the trend; no band: today's answer."""
    from types import SimpleNamespace
    from backpost import app, stat_list
    root = tmp_path / "root"
    (root / "reports").mkdir(parents=True)
    (root / "config.yaml").write_text("player_ids: ['Epic:me']\n", encoding="utf-8")
    api = app.Api(SimpleNamespace(), root / "reports", root / "config.yaml")
    hist.build(root / brand.DB_NAME)
    own, picked = api.progress("2v2", "all"), api.progress("2v2", "all", "bronze")
    assert (own["band"], own["band_position"]["band"]) == (None, "Champion II")
    assert (picked["band"], picked["band_position"]["band"]) == ("bronze", "Bronze")
    key = stat_list.KEPT[0]
    assert api.progress_trend("2v2", "all", key)["bands"][0]["rank"] == "Champion II"
    assert api.progress_trend("2v2", "all", key, "bronze")["bands"][0]["rank"] == "Bronze"


def test_compare_row_rows_thin_and_missing_bands(tmp_path, monkeypatch):
    """`bands`: the eight ranks in ladder order; under 50 replays a band has no numbers (its segment is off). The
    engine alone holds the limit for a count: 499 replays send it, 500 send none. A pick of a band with no numbers draws
    the page with no band. 1v1 returns the same eight-band row from the band file."""
    import copy
    from backpost import rank_benchmarks, stat_list
    hist.build(tmp_path / brand.DB_NAME)
    con = db.connect(tmp_path / brand.DB_NAME)
    p = progress.progress(con, "3v3", "90d", now=hist.NOW)
    assert [b["key"] for b in p["bands"]] == list(rank_benchmarks.BAND_ORDER)
    assert [b["label"] for b in p["bands"]] == [rank_benchmarks.LABELS[b] for b in rank_benchmarks.BAND_ORDER]
    assert all(b["numbers"] for b in p["bands"]), p["bands"]
    data = copy.deepcopy(stat_list.baseline_data())
    data["playlists"]["13"]["bronze"]["n_replays"] = 62
    data["playlists"]["13"]["silver"]["n_replays"] = 499
    data["playlists"]["13"]["gold"]["n_replays"] = 500
    data["playlists"]["13"]["ssl"]["n_replays"] = 31
    monkeypatch.setattr(stat_list, "baseline_data", lambda path=None: data)
    q = progress.progress(con, "3v3", "90d", now=hist.NOW)
    rows = {b["key"]: b for b in q["bands"]}
    assert (rows["bronze"]["replays"], rows["bronze"]["numbers"]) == (62, True)
    assert (rows["silver"]["replays"], rows["silver"]["numbers"]) == (499, True)
    assert (rows["gold"]["replays"], rows["gold"]["numbers"]) == (None, True)
    assert (rows["ssl"]["replays"], rows["ssl"]["numbers"]) == (31, False)
    thin = progress.progress(con, "3v3", "90d", now=hist.NOW, band="bronze")
    assert thin["compare"] == "bronze"
    assert progress.stat_trend(con, "3v3", "90d", stat_list.KEPT[0], now=hist.NOW, band="bronze")["bands"][0]["rank"] == "Bronze"
    off = progress.progress(con, "3v3", "90d", now=hist.NOW, band="ssl")
    assert off["band"] == "ssl" and off["moving"]["state"] == "no_band"
    assert [b["key"] for b in progress.progress(con, "1v1", "90d", now=hist.NOW)["bands"]] == list(rank_benchmarks.BAND_ORDER)
    con.close()


def test_1v1_answers_with_its_band_row_and_its_own_top_share(tmp_path):
    """1v1 on the playlist switch: the engine answers "1v1" with the band file's 1v1 cells (a compare row of every
    band, the own band compared); a 1v1 reading gives the "Top X%" line. The own band follows the threshold file's 1v1 floors
    (the shipped file has them: 1,000 MMR is Champion); a file with no 1v1 floors leaves it unknown."""
    from backpost import rank_benchmarks as rb
    con = db.connect(tmp_path / brand.DB_NAME)
    for i in range(6):
        db.insert_game(con, {"path": f"d{i}.replay", "player_id": "Epic:me", "played_at": f"2026-11-0{i + 1} 20-00-00",
                             "playlist_id": 10, "team_size": 1, "won": i % 2, "percent_supersonic_speed": 10.0})
    con.execute("INSERT INTO mmr (playlist, value, entered_at, source, account_id) VALUES (10, 1000, "
                "'2026-11-06T22:00:00+00:00', 'psynet', 'Epic:me')")
    con.commit()
    p = progress.progress(con, "1v1", "all", now=hist.NOW)
    assert (p["playlist"], p["empty"], p["games"]) == ("1v1", False, 6)
    own = rb.default_band(10, 1000, rb.thresholds()) if "10" in rb.thresholds() else None
    assert [(b["key"], b["numbers"]) for b in p["bands"]] == [(b, True) for b in rb.BAND_ORDER]
    assert (p["compare"], p["own_band"], p["band"]) == (own, own, None)
    assert own == "champion"  # the shipped file: the Champion floor 980 is under 1,000
    # 1,000 MMR in 1v1: between the Champion I floor (980, 0.4458 %) and Champion II (1,040, 0.1959 %), log-linear
    assert p["rank"]["value"] == 1000 and p["rank"]["top"]["text"] == "0.34", p["rank"]["top"]
    assert p["rank"]["top"]["floor"] is False and 0.1959 < p["rank"]["top"]["share"] < 0.4458
    assert progress.progress(con, "1v1", "all", now=hist.NOW, band="bronze")["band"] == "bronze"
    con.close()


def test_rank_card_share_follows_the_reading_inside_its_tier(tmp_path, monkeypatch):
    """On the Rank card: the share of the newest reading, kept inside its stored tier (e.g. Champion II 2v2
    at 1,148 MMR reads the Champion II floor share, never more than its tier); it never follows a band pick. A stale or
    empty table, or no reading, hides it."""
    import json as _json
    from backpost import rank_percentile
    built = hist.build(tmp_path / brand.DB_NAME)
    con = db.connect(tmp_path / brand.DB_NAME)
    p = progress.progress(con, "2v2", "90d", now=hist.NOW)
    assert (p["rank"]["label"], p["rank"]["value"]) == ("Champion II", built["mmr_last"])
    # the MMR alone reads about 5.5 % (over the Champion II floor share of 4.6073 %): the tier keeps it at 4.6073 %
    assert rank_percentile.top_share(11, built["mmr_last"], today=hist.NOW.date()).share * 100 > 5
    assert p["rank"]["top"] == {"share": 4.6073, "floor": False, "text": "4.6", "season": 24}, p["rank"]["top"]
    assert progress.progress(con, "2v2", "90d", now=hist.NOW, band="bronze")["rank"]["top"] == p["rank"]["top"]
    con.execute("DELETE FROM mmr WHERE playlist = 13")
    con.commit()
    assert progress.progress(con, "3v3", "90d", now=hist.NOW)["rank"]["top"] is None
    stale = tmp_path / "stale.json"
    table = _json.loads(rank_percentile.DEFAULT_TABLE_PATH.read_text(encoding="utf-8"))
    stale.write_text(_json.dumps({**table, "season": "f22", "season_end": "2025-01-01"}), encoding="utf-8")
    monkeypatch.setattr(rank_percentile, "DEFAULT_TABLE_PATH", stale)
    assert progress.progress(con, "2v2", "90d", now=hist.NOW)["rank"]["top"] is None
    empty = tmp_path / "empty.json"
    empty.write_text(_json.dumps({**table, "playlists": {}}), encoding="utf-8")
    monkeypatch.setattr(rank_percentile, "DEFAULT_TABLE_PATH", empty)
    assert progress.progress(con, "2v2", "90d", now=hist.NOW)["rank"]["top"] is None
    con.close()


# --- progress hover ---
# On the Progress page a pointer over a chart shows the value of the point under it.
#
# - Static pins on ui/src/surfaces/Progress.tsx: one Plot draws every chart and owns the readout (nearest point along
#   x, the arrows, a marker); the readout's numbers go through the page's one formatter (progressNumber, or the stat
#   registry's statValue on the Stat trend card, as its head numbers do); no second formatter.
# - The surface: tools/ui_chart_readout.mjs drives the built bundle (backpost/static/ui) with a known data set of five points per
#   chart: the first, the middle and the last point under the pointer, the readout inside the chart's box with no layout
#   shift, hidden when the pointer leaves; the keyboard.
#   The source pins on Progress.tsx and progress.css left; the readout's place is drawn in
#   test_progress_page_slow.py test_readout_css_lies_over_the_chart.
ROOT = Path(__file__).resolve().parents[1]


def test_engine_sends_the_count_before_thinning():
    from datetime import datetime, timedelta
    from backpost import progress
    start = datetime(2026, 1, 1).astimezone()
    every = [{"when": start + timedelta(hours=i), "won": i % 3 == 0, "game_id": 1, "key": f"m{i}"} for i in range(1000)]
    record = progress._record(every, every, 1, 1)
    # Settled, the first 39 games hold no mean (a range of 1,000 games takes a window of 40)
    assert record["window"] == 40
    # the even pick, plus the line's first highest (35 %) and first lowest (32.5 %) point, which that pick lacks
    assert (record["rolling_n"], len(record["rolling"]), len(record["rolling_at"])) == (961, 402, 402)
    assert record["rolling_keep"] == [0, 1] and record["rolling"][:2] == [35.0, 32.5]
    short = progress._record(every[:30], every[20:30], 1, 1)
    assert short["rolling_n"] == 10 and len(short["rolling"]) == 10
    # Under 20 games of the playlist no point is the rate of 20 games: no line (the card says when it starts)
    few = progress._record(every[:19], every[:19], 1, 1)
    assert (few["rolling"], few["rolling_at"], few["rolling_n"]) == ([], [], 0)
    assert len(progress._record(every[:25], every[:25], 1, 1)["rolling"]) == 6
    _, rolling, known, total = progress._series(every, every, {r["key"]: float(i % 7) for i, r in enumerate(every)})
    assert len(rolling) == 991 and len(known) == total == 1000  # the cards and the trend thin this one series


# --- last trend ---
# The last 10 games are drawn as a trend, and the average line shows the number or percentage.
#
# Data: report.last_series gives the stat in the player's last 10 playlist games, oldest to newest, this game last
# (the games report.last_n averages); every "This game" row (debrief._rows) carries it as last_series with its average
# last_mean, set with last10 only.
# Render: tests/fixtures/last_trend.mjs drives the built sheet and the app's match view in Edge headless: each row
# draws the trend (points oldest to newest, the dot on this game), the dashed average line mid-height with the number as
# its label; fewer than 2 earlier games or an older report: the number alone. Fits 720x820 and 533x607.
# The committed g83 sheet fixtures (real game numbers) are private: test_progress_page_private.py checks their series.


def _game(con, gid):
    cur = con.execute("SELECT * FROM games WHERE id = ?", (gid,))
    return dict(zip([c[0] for c in cur.description], cur.fetchone()))


def _db(tmp_path, support, scores, shots):
    starts = [f"2026-10-{i + 1:02d} 18-00-00" for i in range(len(scores))]
    con, ids = support._games_db(tmp_path, starts)
    for gid, score, shot in zip(ids, scores, shots):
        con.execute("UPDATE games SET score = ?, shots = ? WHERE id = ?", (score, shot, gid))
    con.commit()
    return con, ids


def test_last_series_ten_values_oldest_to_newest_this_game_last(tmp_path, support):
    from backpost import report
    scores = [9999, 9999, 510, 420, 310, 140, 280, 160, 380, 620, 315, 210]
    shots = [99, 99, 1, None, 2, 3, 4, None, 5, 6, 7, 8]
    con, ids = _db(tmp_path, support, scores, shots)
    current = _game(con, ids[-1])
    assert report.last_series(con, current, "score") == [510, 420, 310, 140, 280, 160, 380, 620, 315, 210]
    # a game with no value keeps its slot (None, never zero); the average is of the known values
    assert report.last_series(con, current, "shots") == [1, None, 2, 3, 4, None, 5, 6, 7, 8]
    assert report.last_n(con, current, "shots") == (4.5, 10, 8)
    assert report.last_series(con, current, "score", n=3) == [620, 315, 210]
    # anchored on the game: an older game's series ends with that game and sees no newer one
    assert report.last_series(con, _game(con, ids[5]), "score") == [9999, 9999, 510, 420, 310, 140]
    assert report.last_series(con, current, "score", n=0) == []
    with pytest.raises(ValueError):
        report.last_series(con, current, "not_a_metric")
    con.close()


def test_rows_carry_series_and_average(tmp_path, support):
    from backpost import debrief
    scores = [510, 420, 310, 140, 280, 160, 380, 620, 315, 210, 430]
    shots = [1, None, 2, 3, 4, None, 5, 6, 7, 8, 0]
    con, ids = _db(tmp_path, support, scores, shots)
    rows = {row["key"]: row for row in debrief._rows(con, _game(con, ids[-1]), None, refs=False)}
    score = rows["score"]
    assert score["last_series"] == [420.0, 310.0, 140.0, 280.0, 160.0, 380.0, 620.0, 315.0, 210.0, 430.0]
    assert score["last_series"][-1] == 430.0  # this game last
    assert score["last_mean"] == pytest.approx(326.5) and score["last10"] == "327"
    assert score["last_text"] == "your last 10: 327" and score["last_slots"] == 10
    shot = rows["shots"]
    assert shot["last_series"] == [None, 2.0, 3.0, 4.0, None, 5.0, 6.0, 7.0, 8.0, 0.0]
    assert shot["last_mean"] == pytest.approx(35 / 8) and shot["last10"] == "4.4"
    con.close()

    # fewer than 3 known games: no last10, so no series either (the row shows nothing for your last 10)
    (tmp_path / "few").mkdir()
    con, ids = _db(tmp_path / "few", support, [300, 400], [1, 2])
    for row in debrief._rows(con, _game(con, ids[-1]), None, refs=False):
        assert row["last10"] is None and row["last_series"] is None and row["last_mean"] is None, row
    con.close()


def test_moving_row_colour_follows_its_list_never_green_in_away(tmp_path):
    """A higher-is-better stat already above target that rises further sits in 'away' and is red (worse), not green."""
    from backpost import stat_list
    hist.build(tmp_path / brand.DB_NAME)
    con = db.connect(tmp_path / brand.DB_NAME)
    key = "movement.percent_supersonic_speed"
    assert stat_list.better_side(11, key) == "higher"
    own = stat_list.band_cell(11, "champion")[key]
    nxt = stat_list.band_cell(11, "grand-champion")[key]
    target, width = float(nxt["median"]), float(own["p75"]) - float(own["p25"])
    every = [{"when": hist.NOW - timedelta(hours=24 - i), "won": True, "game_id": 8000 + i, "key": f"clr-{i}"}
             for i in range(24)]
    # Before is already above target (+0.5 width), now rises further away (+1.5 width): change > 0 yet moved AWAY
    by_match = {r["key"]: {key: target + (1.5 if i >= 14 else 0.5) * width} for i, r in enumerate(every)}
    m = progress.moving(con, 11, every, every, by_match)
    away_row = next(r for r in m["away"] if r["key"] == key)
    assert away_row["change"] > 0 and away_row["side"] == "away" and away_row["tone"] == "worse"
    assert away_row["better"] == "lower"  # aligned with 'away' so UI never colours it green
    con.close()


def test_progress_memo_hits_no_db_on_second_read_until_new_game_lands(tmp_path):
    """A second progress() read hits no stat_values query and reads games only for its cache key until a new game is
    inserted."""
    from backpost import stats_store
    hist.build(tmp_path / brand.DB_NAME)
    con = db.connect(tmp_path / brand.DB_NAME)
    progress._CACHE.clear()
    first = progress.progress(con, "2v2", "90d", now=hist.NOW)
    sqls: list[str] = []
    con.set_trace_callback(sqls.append)
    second = progress.progress(con, "2v2", "30d", now=hist.NOW)
    con.set_trace_callback(None)
    assert not any("FROM stat_values" in s for s in sqls), sqls
    assert len([s for s in sqls if "FROM games" in s]) == 1, sqls
    assert second["total_games"] == first["total_games"]
    # A new game lands: the memo invalidates and the next read sees it
    when = hist.header(hist.NOW - timedelta(minutes=5))
    db.insert_game(con, {"path": "memo-new.replay", "player_id": hist.OWNER, "played_at": when,
                         "playlist_id": 11, "team_size": 2, "won": 1, "game_key": "memo-new-1"})
    stats_store.write_stats(con, "memo-new-1", [{"player": hist.OWNER, "key": "movement.percent_high_air",
                                                 "value": 9.0, "is_owner": True}], "site_aligned", "v1", played_at=when)
    con.commit()
    third = progress.progress(con, "2v2", "90d", now=hist.NOW)
    assert third["total_games"] == first["total_games"] + 1
    con.close()


def test_picker_rows_carry_last10_before10_change_side_and_series(tmp_path):
    """Find a stat picker rows cover all 13 kept stats with last-10, 10-before, change, side and trend series."""
    from backpost import stat_list, stats_store
    con = db.connect(tmp_path / brand.DB_NAME)
    high, flat = "movement.percent_high_air", "positioning.avg_distance_to_ball"
    assert stat_list.better_side(11, high) == "higher" and stat_list.better_side(11, flat) is None
    for i in range(20):
        when = hist.header(hist.NOW - timedelta(hours=30 - i))
        mk = f"pick-{i}"
        db.insert_game(con, {"path": f"{mk}.replay", "player_id": hist.OWNER, "played_at": when,
                             "playlist_id": 11, "team_size": 2, "won": 1, "game_key": mk})
        stats_store.write_stats(con, mk, [
            {"player": hist.OWNER, "key": high, "value": 10.0 if i >= 10 else 5.0, "is_owner": True},
            {"player": hist.OWNER, "key": flat, "value": 30.0 if i >= 10 else 20.0, "is_owner": True},
        ], "site_aligned", "v1", played_at=when)
    con.commit()
    got = stat_list.owner_stat_keys(con, "2v2")
    assert [r["key"] for r in got["rows"]] == list(stat_list.KEPT)
    by = {r["key"]: r for r in got["rows"]}
    assert (by[high]["last"], by[high]["before"], by[high]["change"], by[high]["side"]) == (10.0, 5.0, 5.0, "toward")
    assert len(by[high]["series"]) == 20 and by[high]["series"][0] == 5.0 and by[high]["series"][-1] == 10.0
    assert (by[flat]["last"], by[flat]["before"], by[flat]["change"], by[flat]["side"]) == (30.0, 20.0, 10.0, None)
    con.close()


def test_short_game_counts_in_progress_record_but_stays_out_of_trends_and_rolling_means(tmp_path):
    """A 105 s read game counts in Progress games and win/loss record, but stat_trend, rolling means and moving
    lists leave it out."""
    from backpost import stats_store
    con = db.connect(tmp_path / brand.DB_NAME)
    key = "movement.percent_supersonic_speed"
    try:
        for i in range(6):
            when = hist.header(hist.NOW - timedelta(hours=20 - i))
            mk = f"full-{i}"
            db.insert_game(con, {"path": f"{mk}.replay", "player_id": hist.OWNER, "played_at": when,
                                 "playlist_id": 11, "team_size": 2, "duration_s": 300.0, "won": 1, "game_key": mk})
            stats_store.write_stats(con, mk, [{"player": hist.OWNER, "key": key, "value": 10.0, "is_owner": True}],
                                    "site_aligned", "v1", played_at=when)
        short_when = hist.header(hist.NOW - timedelta(hours=1))
        db.insert_game(con, {"path": "forfeit.replay", "player_id": hist.OWNER, "played_at": short_when,
                             "playlist_id": 11, "team_size": 2, "duration_s": 105.0, "won": 0,
                             "game_key": "short-forfeit"})
        stats_store.write_stats(con, "short-forfeit",
                                [{"player": hist.OWNER, "key": key, "value": 90.0, "is_owner": True}],
                                "site_aligned", "v1", played_at=short_when)
        con.commit()
        prog = progress.progress(con, "2v2", "all", now=hist.NOW)
        assert (prog["games"], prog["record"]["wins"], prog["record"]["losses"]) == (7, 6, 1)
        trend = progress.stat_trend(con, "2v2", "all", key, now=hist.NOW)
        assert (trend["games"], trend["n"], trend["total"]) == (6, 6, 6)
        assert trend["mean"] == 10.0 and trend["recent"] == 10.0
        assert all(v == 10.0 for _, v in trend["rolling"])
    finally:
        con.close()


def test_progress_uses_warm_shared_loader_with_no_stat_values_read(tmp_path):
    """When stat_views.owner_games is warm on a file DB, progress.progress and stat_trend run zero stat_values
    statements and match the old owner_match_values reader (and an in-memory DB) key for key across 2v2, 3v3,
    abandoned, short, and non-owner rows. 1v1 keeps its own read: its trend of a stat 1v1 hides answers as before."""
    from backpost import lobby_baseline, stat_views, stats_store
    con = db.connect(tmp_path / brand.DB_NAME)
    mem = db.connect(":memory:")
    key = "movement.percent_supersonic_speed"
    try:
        for i in range(22):
            when = hist.header(hist.NOW - timedelta(hours=50 - i))
            mk = f"shared-2v2-{i}"
            db.insert_game(con, {"path": f"{mk}.replay", "player_id": hist.OWNER, "played_at": when,
                                 "playlist_id": 11, "team_size": 2, "duration_s": 300.0, "won": i % 2, "game_key": mk})
            val = 10.0 + (i if i < 12 else 20 + i)
            stats_store.write_stats(con, mk, [
                {"player": hist.OWNER, "key": key, "value": val, "is_owner": True},
                {"player": "Epic:mate1", "key": key, "value": 99.0, "is_owner": False},
            ], "site_aligned", "v1", played_at=when)
        for i in range(6):
            when = hist.header(hist.NOW - timedelta(hours=20 - i))
            mk = f"shared-3v3-{i}"
            db.insert_game(con, {"path": f"{mk}.replay", "player_id": hist.OWNER, "played_at": when,
                                 "playlist_id": 13, "team_size": 3, "duration_s": 300.0, "won": i % 2, "game_key": mk})
            stats_store.write_stats(con, mk, [
                {"player": hist.OWNER, "key": key, "value": 12.0 + i, "is_owner": True},
                {"player": "Epic:mate1", "key": key, "value": 88.0, "is_owner": False},
            ], "site_aligned", "v1", played_at=when)
        for i in range(3):
            when = hist.header(hist.NOW - timedelta(hours=10 - i))
            mk = f"shared-1v1-{i}"
            db.insert_game(con, {"path": f"{mk}.replay", "player_id": hist.OWNER, "played_at": when,
                                 "playlist_id": 10, "team_size": 1, "duration_s": 300.0, "won": i % 2, "game_key": mk})
            stats_store.write_stats(con, mk, [
                {"player": hist.OWNER, "key": key, "value": 30.0 + i, "is_owner": True},
                {"player": hist.OWNER, "key": "core.assists", "value": 1.0, "is_owner": True},
            ], "site_aligned", "v1", played_at=when)
        # Abandoned game and short game: excluded from stat_views.owner_games and Progress averages
        ab_when = hist.header(hist.NOW - timedelta(hours=3))
        ab_gid = db.insert_game(con, {"path": "ab.replay", "player_id": hist.OWNER, "played_at": ab_when,
                                      "playlist_id": 11, "team_size": 2, "duration_s": 300.0, "won": 0,
                                      "match_guid": "ABAB1111", "game_key": "shared-ab"})
        db.insert_match(con, "ABAB1111", hist.NOW.isoformat(), "2v2", 11, 0, 2, 0, "abandoned", "v1", hist.OWNER)
        con.execute("UPDATE matches SET game_id = ? WHERE match_guid = 'ABAB1111'", (ab_gid,))
        stats_store.write_stats(con, "ABAB1111", [{"player": hist.OWNER, "key": key, "value": 95.0, "is_owner": True}],
                                "site_aligned", "v1", played_at=ab_when)
        sh_when = hist.header(hist.NOW - timedelta(hours=2))
        db.insert_game(con, {"path": "sh.replay", "player_id": hist.OWNER, "played_at": sh_when,
                             "playlist_id": 11, "team_size": 2, "duration_s": 105.0, "won": 0, "game_key": "shared-sh"})
        stats_store.write_stats(con, "shared-sh", [{"player": hist.OWNER, "key": key, "value": 96.0, "is_owner": True}],
                                "site_aligned", "v1", played_at=sh_when)
        for pid, mmr_val in ((11, 1220), (13, 1180)):
            con.execute("INSERT INTO mmr (playlist, value, entered_at, source, account_id) VALUES (?, ?, ?, ?, ?)",
                        (pid, mmr_val, hist.NOW.isoformat(), "manual", hist.OWNER))
        con.commit()
        con.backup(mem)

        for pid in (11, 13):  # the lobbies read the other players' values once, in their own memo
            lobby_baseline.read(con, pid, hist.OWNER, hist.NOW)
        progress._CACHE.clear()
        stat_views._CACHE.clear()
        warm = stat_views.owner_games(con)
        assert len(warm) == 31

        sqls: list[str] = []
        con.set_trace_callback(sqls.append)
        try:
            got_2v2 = progress.progress(con, "2v2", "all", now=hist.NOW)
            got_3v3 = progress.progress(con, "3v3", "all", now=hist.NOW)
            got_trend = progress.stat_trend(con, "2v2", "all", key, now=hist.NOW)
        finally:
            con.set_trace_callback(None)
        assert not any("FROM stat_values" in s for s in sqls), [s for s in sqls if "FROM stat_values" in s]
        # 1v1: the shared loader drops the stats 1v1 hides, so its trend keeps the playlist's own read
        got_solo = progress.stat_trend(con, "1v1", "all", "core.assists", now=hist.NOW)
        assert got_solo["n"] == 3

        # In-memory DB has no stamp and no shared cache: takes the owner_match_values path
        mem_sqls: list[str] = []
        mem.set_trace_callback(mem_sqls.append)
        try:
            want_2v2 = progress.progress(mem, "2v2", "all", now=hist.NOW)
            want_3v3 = progress.progress(mem, "3v3", "all", now=hist.NOW)
            want_trend = progress.stat_trend(mem, "2v2", "all", key, now=hist.NOW)
        finally:
            mem.set_trace_callback(None)
        assert any("FROM stat_values" in s for s in mem_sqls), mem_sqls
        assert got_2v2 == want_2v2
        assert got_3v3 == want_3v3
        assert got_trend == want_trend
        assert got_solo == progress.stat_trend(mem, "1v1", "all", "core.assists", now=hist.NOW)
        assert got_2v2["moving"]["state"] == "ready"
    finally:
        con.close()
        mem.close()
        progress._CACHE.clear()
        stat_views._CACHE.clear()


def test_progress_falls_back_when_games_have_no_player_id(tmp_path):
    """Games with player_id IS NULL (owner_id is None) cannot be keyed by owner_game_values and keep today's
    owner_match_values answer."""
    from backpost import stat_views, stats_store
    con = db.connect(tmp_path / brand.DB_NAME)
    key = "movement.percent_supersonic_speed"
    try:
        for i in range(6):
            when = hist.header(hist.NOW - timedelta(hours=10 - i))
            mk = f"null-owner-{i}"
            db.insert_game(con, {"path": f"{mk}.replay", "player_id": None, "played_at": when,
                                 "playlist_id": 11, "team_size": 2, "duration_s": 300.0, "won": 1, "game_key": mk})
            stats_store.write_stats(con, mk, [{"player": hist.OWNER, "key": key, "value": 15.0, "is_owner": True}],
                                    "site_aligned", "v1", played_at=when)
        con.commit()
        progress._CACHE.clear()
        stat_views._CACHE.clear()
        trend = progress.stat_trend(con, "2v2", "all", key, now=hist.NOW)
        assert (trend["games"], trend["n"], trend["mean"]) == (6, 6, 15.0)
    finally:
        con.close()
        progress._CACHE.clear()
        stat_views._CACHE.clear()


# --- Rank card across season resets ---
def _seed_rank_world(con, games_times, mmr_rows, *, playlist_id=11, team_size=2, prefix="sr"):
    for i, when in enumerate(games_times):
        db.insert_game(con, {
            "path": f"{prefix}-{i}.replay", "player_id": hist.OWNER, "played_at": hist.header(when),
            "playlist_id": playlist_id, "team_size": team_size, "won": i % 2, "game_key": f"{prefix}-{i}",
        })
    for when, value, tier in mmr_rows:
        con.execute(
            "INSERT INTO mmr (playlist, value, entered_at, source, account_id, tier) VALUES (?, ?, ?, 'psynet', ?, ?)",
            (playlist_id, value, when.isoformat(timespec="seconds"), hist.OWNER, tier),
        )
    con.commit()


def test_rank_card_counts_from_season_start_with_two_readings_after(tmp_path):
    """A range spanning season 25 start (1510 before, 1441 and 1534 after): delta is 93, first is 1441,
    since is the 1441 reading's local date, season_start is the start's ms, series keeps all three points."""
    from datetime import datetime, timezone
    from backpost import season_reset
    s25 = dict(season_reset.SEASON_CALENDAR)[25]
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    r1 = datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc)
    r2 = datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc)
    r3 = datetime(2026, 12, 18, 20, 0, tzinfo=timezone.utc)
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        games = [r1 + timedelta(hours=i) for i in range(6)]
        _seed_rank_world(con, games, [(r1, 1510, 19), (r2, 1441, 19), (r3, 1534, 19)])
        rank = progress.progress(con, "2v2", "30d", now=now)["rank"]
        assert rank["value"] == 1534
        assert rank["delta"] == 93
        assert rank["first"] == 1441
        assert rank["readings"] == 2
        assert rank["since"] == r2.astimezone().date().isoformat()
        assert rank["season_start"] == int(s25.timestamp() * 1000)
        assert [v for _, v in rank["series"]] == [1510, 1441, 1534]
        assert rank["top"] is None  # 6 days into season 25 with no games counter
    finally:
        con.close()


def test_rank_card_fewer_than_two_readings_after_season_start(tmp_path):
    """With one reading after the season start, or none: delta is None, top is None, headline stays newest,
    series holds the range's points, and season_start is set."""
    from datetime import datetime, timezone
    from backpost import season_reset
    s24 = dict(season_reset.SEASON_CALENDAR)[24]
    # Pick 30 days into season 24 so top would be shown if not blocked by fewer-than-two readings
    now = s24 + timedelta(days=30)
    before1 = s24 - timedelta(days=5)
    before2 = s24 - timedelta(days=2)
    after1 = s24 + timedelta(days=20)
    # Case 1: one reading after season start
    con1 = db.connect(tmp_path / "one.db")
    try:
        games = [before1 + timedelta(hours=i) for i in range(6)]
        _seed_rank_world(con1, games, [(before1, 1400, 18), (before2, 1420, 19), (after1, 1380, 18)])
        rank = progress.progress(con1, "2v2", "90d", now=now)["rank"]
        assert (rank["value"], rank["label"]) == (1380, "Champion III")
        assert rank["delta"] is None and rank["top"] is None
        assert rank["readings"] == 1 and rank["first"] == 1380
        assert rank["since"] == after1.astimezone().date().isoformat()
        assert rank["season_start"] == int(s24.timestamp() * 1000)
        assert [v for _, v in rank["series"]] == [1400, 1420, 1380]
    finally:
        con1.close()
    # Case 2: zero readings after season start
    con0 = db.connect(tmp_path / "none.db")
    try:
        games = [before1 + timedelta(hours=i) for i in range(6)]
        _seed_rank_world(con0, games, [(before1, 1400, 18), (before2, 1420, 19)])
        rank = progress.progress(con0, "2v2", "90d", now=now)["rank"]
        assert (rank["value"], rank["label"]) == (1420, "Grand Champion I")
        assert rank["delta"] is None and rank["top"] is None
        assert rank["readings"] == 0 and rank["first"] is None and rank["since"] is None
        assert rank["season_start"] == int(s24.timestamp() * 1000)
        assert [v for _, v in rank["series"]] == [1400, 1420]
    finally:
        con0.close()


def test_rank_card_no_season_start_inside_range(tmp_path):
    """A range with no season start inside behaves as today with season_start None."""
    from datetime import datetime, timezone
    now = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    r1 = datetime(2026, 11, 1, 20, 0, tzinfo=timezone.utc)
    r2 = datetime(2026, 11, 10, 20, 0, tzinfo=timezone.utc)
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        games = [r1 + timedelta(hours=i) for i in range(6)]
        _seed_rank_world(con, games, [(r1, 1420, 19), (r2, 1490, 19)])
        rank = progress.progress(con, "2v2", "30d", now=now)["rank"]
        assert rank["season_start"] is None
        assert (rank["value"], rank["first"], rank["delta"], rank["readings"]) == (1490, 1420, 70, 2)
        assert rank["since"] is None
        assert [v for _, v in rank["series"]] == [1420, 1490]
        assert rank["top"] is not None and rank["top"]["season"] == 24
    finally:
        con.close()


def test_a_counter_read_before_the_season_start_does_not_end_the_wait(tmp_path):
    """Reported fault: last season's counter of 150 is no count of this season's games. "Top X%" waits for a read at
    or after the start, or for the 14 days of a player with no counter."""
    from backpost import season_reset
    start = dict(season_reset.SEASON_CALENDAR)[25]
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        def top(days):
            return progress.rank_top(11, 1490, 19, start + timedelta(days=days), con=con, account_id=hist.OWNER)

        db.record_games_counter(con, hist.OWNER, 11, 150, (start - timedelta(seconds=1)).isoformat())
        assert top(1) is None and top(14) is not None
        db.record_games_counter(con, hist.OWNER, 11, 150, start.isoformat())
        assert top(1) is not None
    finally:
        con.close()


def test_rank_top_season_rules_and_games_counter(tmp_path):
    """Top X% across seasons 24, 25 (14-day wait vs stored games counter), and 26 against the season 24 table."""
    from datetime import datetime, timezone
    from backpost import season_reset
    cal = dict(season_reset.SEASON_CALENDAR)
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        # Season 26 against season 24 table: hidden
        s26 = {"season": 26, "start": cal[25] + timedelta(days=94)}
        assert progress.rank_top(11, 1490, 19, s26["start"] + timedelta(days=30), con=con, account_id=hist.OWNER,
                                 season=s26) is None
        # Season 25, no counter: 20 days after shown, 10 days after hidden
        shown_20d = progress.rank_top(11, 1490, 19, cal[25] + timedelta(days=20), con=con, account_id=hist.OWNER)
        assert shown_20d is not None and shown_20d["season"] == 24
        assert progress.rank_top(11, 1490, 19, cal[25] + timedelta(days=10), con=con, account_id=hist.OWNER) is None
        # Season 25, stored counter of 9: hidden even 30 days in
        db.record_games_counter(con, hist.OWNER, 11, 9, (cal[25] + timedelta(days=2)).isoformat())
        con.commit()
        assert progress.rank_top(11, 1490, 19, cal[25] + timedelta(days=30), con=con, account_id=hist.OWNER) is None
        # Season 25, stored counter of 10: shown even 5 days in
        db.record_games_counter(con, hist.OWNER, 11, 10, (cal[25] + timedelta(days=3)).isoformat())
        con.commit()
        shown_10g = progress.rank_top(11, 1490, 19, cal[25] + timedelta(days=5), con=con, account_id=hist.OWNER)
        assert shown_10g is not None and shown_10g["season"] == 24
        # Season 24 against season 24 table: shown
        shown_s24 = progress.rank_top(11, 1490, 19, cal[24] + timedelta(days=1), con=con, account_id=hist.OWNER)
        assert shown_s24 is not None and shown_s24["season"] == 24
    finally:
        con.close()


def test_rank_card_no_season_and_raising_season_read(tmp_path, monkeypatch, capsys):
    """When season_reset returns no season, Top X% follows the age rule as today; when season_reset raises,
    the Rank card falls back to today's behaviour and logs one warning across playlists and repeated reads."""
    from datetime import datetime, timezone
    from backpost import logutil, season_reset
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    r1 = datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc)
    r2 = datetime(2026, 12, 18, 20, 0, tzinfo=timezone.utc)
    con = db.connect(tmp_path / brand.DB_NAME)
    logutil.reset()
    try:
        games = [r1 + timedelta(hours=i) for i in range(6)]
        _seed_rank_world(con, games, [(r1, 1420, 19), (r2, 1490, 19)], playlist_id=11, team_size=2, prefix="sr2")
        _seed_rank_world(con, games, [(r1, 1420, 19), (r2, 1490, 19)], playlist_id=13, team_size=3, prefix="sr3")
        _seed_rank_world(con, games, [(r1, 1160, 19), (r2, 1190, 19)], playlist_id=10, team_size=1, prefix="sr1")
        # No season from season_reset: behaves as today (age rule keeps season 24 table fresh on 2026-12-20)
        monkeypatch.setattr(season_reset, "season_starts", lambda *a, **k: [])
        monkeypatch.setattr(season_reset, "current_season", lambda *a, **k: None)
        no_s = progress.progress(con, "2v2", "30d", now=now)["rank"]
        assert no_s["season_start"] is None and no_s["delta"] == 70 and no_s["top"] is not None
        # Raising season read: card stays up as today and logs one warning across all playlists, not one per read
        capsys.readouterr()

        def boom(*_a, **_k):
            raise RuntimeError("season read failed")

        monkeypatch.setattr(season_reset, "season_starts", boom)
        monkeypatch.setattr(season_reset, "current_season", boom)
        fallback = progress.progress(con, "2v2", "30d", now=now)["rank"]
        assert fallback == no_s
        assert progress.progress(con, "3v3", "30d", now=now)["rank"]["delta"] == 70
        assert progress.progress(con, "1v1", "30d", now=now)["rank"]["delta"] == 30
        out = capsys.readouterr().out
        assert out.count("progress: warning season read: RuntimeError: season read failed") == 1, out
    finally:
        logutil.reset()
        con.close()


def test_new_counter_fall_refreshes_rank_card_with_warm_cache(tmp_path):
    """A new counter fall or `now` passing a calendar start refreshes the Rank card while progress._CACHE is warm."""
    from datetime import datetime, timezone
    from backpost import season_reset
    now = datetime(2027, 4, 1, 12, 0, tzinfo=timezone.utc)
    r1 = datetime(2027, 3, 10, 20, 0, tzinfo=timezone.utc)
    fall_t = datetime(2027, 3, 15, 18, 0, tzinfo=timezone.utc)
    r2 = datetime(2027, 3, 18, 20, 0, tzinfo=timezone.utc)
    r3 = datetime(2027, 3, 25, 20, 0, tzinfo=timezone.utc)
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        games = [r1 + timedelta(hours=i) for i in range(6)]
        _seed_rank_world(con, games, [(r1, 1510, 19), (r2, 1500, 19), (r3, 1520, 19)])
        db.record_games_counter(con, hist.OWNER, 11, 50, (r1 + timedelta(hours=1)).isoformat())
        con.commit()
        progress._CACHE.clear()
        before = progress.progress(con, "2v2", "30d", now=now)["rank"]
        assert before["season_start"] is None and before["delta"] == 10
        # Record a counter fall (50 -> 1) without adding games or MMR rows: cache stays warm for playlist data
        assert db.record_games_counter(con, hist.OWNER, 11, 1, fall_t.isoformat()) is True
        con.commit()
        after = progress.progress(con, "2v2", "30d", now=now)["rank"]
        assert after["season_start"] == int(fall_t.timestamp() * 1000)
        assert after["season"] == season_reset.SEASON_CALENDAR[-1][0] + 1
        assert after["delta"] == 20 and after["first"] == 1500
    finally:
        con.close()
        progress._CACHE.clear()

    # Calendar start passed by `now` while _CACHE is warm
    s25 = dict(season_reset.SEASON_CALENDAR)[25]
    c1 = s25 - timedelta(days=2)
    c2 = s25 + timedelta(hours=1)
    c3 = s25 + timedelta(hours=2)
    con2 = db.connect(tmp_path / "cal-warm.db")
    try:
        _seed_rank_world(con2, [c1 + timedelta(minutes=10 * i) for i in range(6)],
                         [(c1, 1510, 19), (c2, 1441, 19), (c3, 1534, 19)])
        progress._CACHE.clear()
        pre = progress.progress(con2, "2v2", "30d", now=s25 - timedelta(hours=1))["rank"]
        assert pre["season_start"] is None and pre["delta"] == 24
        post = progress.progress(con2, "2v2", "30d", now=s25 + timedelta(hours=3))["rank"]
        assert post["season_start"] == int(s25.timestamp() * 1000)
        assert post["season"] == 25
        assert post["delta"] == 93 and post["first"] == 1441
    finally:
        con2.close()
        progress._CACHE.clear()


def test_rank_card_season_range_edges_and_ranges(tmp_path):
    """Range edges: start == range_start (outside), start == now (inside), start == reading (counted),
    start > now (outside), two starts in one range (newest wins), plus `all` and `last20` ranges."""
    from datetime import datetime, timezone
    from backpost import season_reset
    cal = dict(season_reset.SEASON_CALENDAR)
    s24, s25 = cal[24], cal[25]
    # start == range_start (30d starts exactly at s25): not inside range
    r_at = s25
    r_later = s25 + timedelta(days=5)
    at_start = progress._rank(11, [(r_at, 1400, 18), (r_later, 1450, 19)], s25, s25 + timedelta(days=30))
    assert at_start["season_start"] is None and at_start["delta"] == 50 and at_start["first"] == 1400
    # start == now: inside range; reading exactly at s25 counts as at/after start
    r_pre = s25 - timedelta(days=2)
    at_now = progress._rank(11, [(r_pre, 1500, 19), (s25, 1440, 19)], s25 - timedelta(days=30), s25)
    assert at_now["season_start"] == int(s25.timestamp() * 1000)
    assert at_now["readings"] == 1 and at_now["first"] == 1440 and at_now["delta"] is None and at_now["top"] is None
    # reading exactly at s25 + one more after: reading at s25 counts as first after start
    with_two = progress._rank(
        11, [(r_pre, 1500, 19), (s25, 1440, 19), (s25 + timedelta(days=2), 1490, 19)],
        s25 - timedelta(days=30), s25 + timedelta(days=5),
    )
    assert with_two["readings"] == 2 and with_two["first"] == 1440 and with_two["delta"] == 50
    # start after now: excluded
    before_s25 = progress._rank(
        11, [(r_pre - timedelta(days=2), 1480, 19), (r_pre, 1500, 19)],
        s25 - timedelta(days=30), s25 - timedelta(seconds=1),
    )
    assert before_s25["season_start"] is None and before_s25["delta"] == 20
    # Two starts (s24 and s25) inside one 90d / all range: newest (s25) wins; last20 spanning vs post-start
    con = db.connect(tmp_path / "edges.db")
    try:
        games = (
            [s24 - timedelta(days=5) + timedelta(hours=i) for i in range(6)]
            + [s24 + timedelta(days=10) + timedelta(hours=i) for i in range(10)]
            + [s25 + timedelta(days=1) + timedelta(hours=i) for i in range(10)]
        )
        readings = [
            (s24 - timedelta(days=4), 1300, 18),
            (s24 + timedelta(days=11), 1510, 19),
            (s25 + timedelta(days=1), 1441, 19),
            (s25 + timedelta(days=3), 1534, 19),
        ]
        _seed_rank_world(con, games, readings)
        now = s25 + timedelta(days=5)
        for rng in ("90d", "all", "last20"):
            rank = progress.progress(con, "2v2", rng, now=now)["rank"]
            assert rank["season_start"] == int(s25.timestamp() * 1000), rng
            assert (rank["delta"], rank["first"], rank["readings"]) == (93, 1441, 2), rng
        # Add 10 more games after s25 so last20 starts after s25: no season start inside last20
        _seed_rank_world(con, [s25 + timedelta(days=2) + timedelta(hours=i) for i in range(10)], [], prefix="sr-late")
        last20_post = progress.progress(con, "2v2", "last20", now=now)["rank"]
        assert last20_post["season_start"] is None and last20_post["delta"] == 93
    finally:
        con.close()


def test_rank_card_since_uses_local_date_near_midnight(tmp_path):
    """`since` is the reading's local date, never a UTC or other-offset date, even when passed non-local tzinfo."""
    from datetime import datetime, timezone
    from backpost import season_reset
    s25 = dict(season_reset.SEASON_CALENDAR)[25]
    # Pick a local reading whose date differs when represented in another fixed timezone offset
    local_r2 = datetime(2026, 12, 15, 22, 0).astimezone()
    off = local_r2.utcoffset() or timedelta(0)
    if off <= timedelta(hours=8):
        other_tz = timezone(off + timedelta(hours=4))
    else:
        local_r2 = datetime(2026, 12, 16, 1, 0).astimezone()
        other_tz = timezone(off - timedelta(hours=4))
    r2_other = local_r2.astimezone(other_tz)
    assert r2_other.date() != local_r2.date()
    r1 = (s25 - timedelta(days=2)).astimezone(other_tz)
    r3 = (local_r2 + timedelta(days=2)).astimezone(other_tz)
    direct = progress._rank(11, [(r1, 1510, 19), (r2_other, 1441, 19), (r3, 1534, 19)],
                            s25 - timedelta(days=10), local_r2 + timedelta(days=5))
    assert direct["since"] == local_r2.date().isoformat()
    # Also verify end-to-end through progress.progress with UTC rows stored in the database
    con = db.connect(tmp_path / "tz.db")
    try:
        r2_utc = local_r2.astimezone(timezone.utc)
        _seed_rank_world(con, [r1.astimezone(timezone.utc) + timedelta(hours=i) for i in range(6)],
                         [(r1.astimezone(timezone.utc), 1510, 19), (r2_utc, 1441, 19),
                          (r3.astimezone(timezone.utc), 1534, 19)])
        rank = progress.progress(con, "2v2", "30d", now=local_r2 + timedelta(days=5))["rank"]
        assert rank["since"] == local_r2.date().isoformat()
    finally:
        con.close()


def test_rank_card_all_playlists_counter_isolation_readonly_no_meta_and_single_call(tmp_path, monkeypatch):
    """1v1/2v2/3v3 all cut from season start; counter of another playlist or account never decides; works on a
    read-only connection and with no meta rows; one progress() call calls season_starts once with owner_id."""
    import sqlite3
    from datetime import datetime, timezone
    from backpost import season_reset
    s25 = dict(season_reset.SEASON_CALENDAR)[25]
    now = s25 + timedelta(days=5)
    r1, r2, r3 = s25 - timedelta(days=3), s25 + timedelta(days=1), s25 + timedelta(days=3)
    db_path = tmp_path / "all-pl.db"
    con = db.connect(db_path)
    try:
        games = [r1 + timedelta(hours=i) for i in range(6)]
        for pid, ts, pfx in ((10, 1, "p1"), (11, 2, "p2"), (13, 3, "p3")):
            _seed_rank_world(con, games, [(r1, 1510, 19), (r2, 1441, 19), (r3, 1534, 19)],
                             playlist_id=pid, team_size=ts, prefix=pfx)
        # Other playlist (3v3) or other account (ALT) counter must never decide 2v2's Top X%
        # The counters rise, as they do inside one season: a fall is the sign of a new one
        db.record_games_counter(con, hist.OWNER, 13, 2, (s25 + timedelta(days=2)).isoformat())
        db.record_games_counter(con, hist.ALT, 11, 2, (s25 + timedelta(days=2)).isoformat())
        con.commit()
        assert progress.rank_top(11, 1490, 19, s25 + timedelta(days=20), con=con, account_id=hist.OWNER) is not None
        db.record_games_counter(con, hist.OWNER, 13, 10, (s25 + timedelta(days=3)).isoformat())
        db.record_games_counter(con, hist.ALT, 11, 10, (s25 + timedelta(days=3)).isoformat())
        con.commit()
        assert progress.rank_top(11, 1490, 19, s25 + timedelta(days=5), con=con, account_id=hist.OWNER) is None
        # Exact 14-day boundary through rank_top (no counter on 2v2)
        assert progress.rank_top(11, 1490, 19, s25 + timedelta(days=14) - timedelta(seconds=1),
                                 con=con, account_id=hist.OWNER) is None
        assert progress.rank_top(11, 1490, 19, s25 + timedelta(days=14),
                                 con=con, account_id=hist.OWNER) is not None
        # Each playlist (1v1, 2v2, 3v3) cuts from season start and passes owner_id once to season_starts
        seen_calls = []
        real_starts = season_reset.season_starts

        def spy(c, account_id=None, now=None):
            seen_calls.append(account_id)
            return real_starts(c, account_id=account_id, now=now)

        monkeypatch.setattr(season_reset, "season_starts", spy)
        for name in ("1v1", "2v2", "3v3"):
            seen_calls.clear()
            rank = progress.progress(con, name, "30d", now=now)["rank"]
            assert seen_calls == [hist.OWNER], (name, seen_calls)
            assert rank["season_start"] == int(s25.timestamp() * 1000), name
            assert (rank["delta"], rank["first"], rank["readings"]) == (93, 1441, 2), name
        # Read-only connection (post-calendar now so season_reset reads meta/mmr/matches too)
        ro = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            ro_rank = progress.progress(ro, "2v2", "30d", now=now)["rank"]
            assert (ro_rank["delta"], ro_rank["first"]) == (93, 1441)
            assert progress.rank_top(11, 1490, 19, s25 + timedelta(days=20),
                                     con=ro, account_id=hist.OWNER) is not None
        finally:
            ro.close()
        # Database with no meta rows
        con.execute("DELETE FROM meta")
        con.commit()
        no_meta = progress.progress(con, "2v2", "30d", now=now)["rank"]
        assert (no_meta["delta"], no_meta["first"]) == (93, 1441)
    finally:
        con.close()


