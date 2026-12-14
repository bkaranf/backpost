"""Tests of the Progress page: history, charts, hover, last-10 trend."""
import json
import sqlite3
from datetime import timedelta
import re
from pathlib import Path
import os
import shutil
import subprocess
import pytest
from rulings import CHEVRON_CHARS
from backpost import brand, db, progress, report_fmt
import helpers_progress_page as hist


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


def test_progress_answer_has_no_stat_cards_key(tmp_path):
    """The strip 'Last 10 games against the 10 before' left: progress() and empty() carry no stats or
    reference_label key."""
    hist.build(tmp_path / brand.DB_NAME)
    con = db.connect(tmp_path / brand.DB_NAME)
    for playlist, range_ in (("2v2", "90d"), ("2v2", "last20"), ("2v2", "all"), ("3v3", "30d")):
        p = progress.progress(con, playlist, range_, now=hist.NOW)
        assert "stats" not in p and "reference_label" not in p, (playlist, range_, sorted(p))
    empty = progress.empty("2v2", "90d")
    assert "stats" not in empty and "reference_label" not in empty, sorted(empty)
    assert not hasattr(progress, "CARD_KEYS") and not hasattr(progress, "_cards")
    con.close()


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
UI = REPO / "ui" / "src"
SURFACES = {"progress": "Progress", "setup": "Setup"}


def read(path):
    data = path.read_bytes()
    assert b"\r" not in data, f"{path.relative_to(REPO)} has CR line endings"
    return data.decode("utf-8")


def spec():
    return json.loads(read(REPO / "ui" / "smoke" / "progress-setup.fixtures.json"))


def test_progress_words_and_the_one_number_formatter():
    # The page's words, tablists, whole percents and tones as drawn: test_progress_page_slow.py (same name).
    # gameLabel gives the caption "Ranked 2v2" / "Ranked 3v3" (run under Node's type stripping)
    import json as _json
    import subprocess as _subprocess
    src = (UI / "gameLabel.ts").as_uri()
    script = (f"import {{ gameLabel, RANKED_PLAYLIST_ID }} from {_json.dumps(src)};\n"
              "console.log(JSON.stringify(['2v2', '3v3'].map(p => gameLabel({playlist_id: RANKED_PLAYLIST_ID[p] ?? null, mode: p}) || p)));")
    out = _subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert _json.loads(out.stdout) == ["Ranked 2v2", "Ranked 3v3"], out.stdout
    st = spec()["states"]
    ninety = st["progress-90d"]
    # The MMR line's rounded ticks, then the dates of the first reading of a day where there is room.
    # The unit after a no-break space (read as a space), the dates in the one form (format.ts dateShort)
    # The Rank card's key above its chart; "Top 5.0%" after the rank name (the Champion II
    # reading held inside its tier)
    assert ninety["expect"]["#pg-rank"] == ("Rank Champion II Top 5.0% 1,148 MMR +98 MMR since Tue 1 Sep MMR per reading "
                                            "Latest 1,000 1,050 1,100 1,150 Tue 1 Sep Tue 6 Oct Tue 10 Nov")
    # W / L and the MMR change keep their tones
    assert (ninety["tone"]["#pg-record .pg-sub > :nth-child(1)"], ninety["tone"]["#pg-record .pg-sub > :nth-child(2)"],
            ninety["tone"]["#pg-rank .pg-sub > :nth-child(1)"]) == ("ok", "warn", "ok")
    # The window drawn is named, by the card's key, not
    # the aside "line: last 20 games"; the chart has round percent ticks and dates
    assert ninety["expect"]["#pg-record"] == ("Win rate 56% 76W 61L in the last 90 days Last 20 games Latest "
                                              "20% 40% 60% 80% Sat 15 Aug Wed 23 Sep Thu 12 Nov")
    assert ninety["expect"]["#pg-activity"].startswith("Games 137 31 sessions 2 without a replay Games per week ")
    assert st["progress-long"]["expect"]["#pg-rank"].startswith("Rank Supersonic Legend Top < 0.054% 2,034 MMR")
    assert (ninety["charts"], ninety["selected"]) == (3, {"#pg-pl": "2v2", "#pg-rng": "90 days"})


def _run_scale(body):
    """Run `body` (JS printing JSON) in node with mmrScale and readingTicks of ui/src/surfaces/progressScale.ts."""
    src = (UI / "surfaces" / "progressScale.ts").as_uri()
    script = f"import {{ mmrScale, readingTicks }} from {json.dumps(src)};\n{body}"
    out = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_mmr_scale_rounded_ticks_hold_every_reading():
    # The MMR line's y ticks are round MMR values at one step,
    # 3 to 5 of them, and every reading lies strictly between the first and the last tick
    got = _run_scale("console.log(JSON.stringify([[1270, 1425], [1325, 1390], [1215, 1460], [1300, 1300], [2034, 800]]"
                     ".map(v => mmrScale(v))));")
    assert got[0] == {"lo": 1250, "hi": 1450, "ticks": [1250, 1300, 1350, 1400, 1450]}
    assert got[1] == {"lo": 1320, "hi": 1400, "ticks": [1320, 1340, 1360, 1380, 1400]}
    for (lo_v, hi_v), s in zip([[1270, 1425], [1325, 1390], [1215, 1460], [1300, 1300], [2034, 800]], got):
        step = s["ticks"][1] - s["ticks"][0]
        assert 3 <= len(s["ticks"]) <= 5 and all(b - a == step for a, b in zip(s["ticks"], s["ticks"][1:])), s
        assert all(t % step == 0 for t in s["ticks"]), s
        assert s["lo"] < min(lo_v, hi_v) and max(lo_v, hi_v) < s["hi"], s


def _run_scales(calls):
    """Scale functions of ui/src/surfaces/progressScale.ts in node: [[name, args], ...] -> their results."""
    src = (UI / "surfaces" / "progressScale.ts").as_uri()
    script = (f"import * as S from {json.dumps(src)};\n"
              f"console.log(JSON.stringify({json.dumps(calls)}.map(([n, a]) => S[n](...a))));")
    out = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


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


def test_every_chart_scale_is_round_and_holds_its_line():
    # Every chart follows the rank graph's principles: the Win rate and the Stat trend
    # take the Rank chart's round ticks: one step of 1, 2, 2.5 or 5 x 10^k, at most 4 bands, every value inside
    lines = [[455, 470, 449, 480, 501], [3.9, 4.6, 5.8, 4.1], [2493, 2310, 3150], [0.2, 0.3, 0.4], [52, 51.5, 53.2]]
    got = _run_scales([["trendScale", [v, False]] for v in lines]
                      + [["trendScale", [[*lines[1], 4.6, 7.7], True]], ["trendScale", [[*lines[4], 60, 70], False]],
                         ["trendScale", [[46, 72, 10, 20], False]], ["trendScale", [[10, 20, -20, -10], False]],
                         ["trendScale", [[], False]],
                         ["rateScale", [[30, 45, 80, 55]]], ["rateScale", [[55, 60, 70, 75]]], ["rateScale", [[50, 50]]],
                         ["trendScale", [[5, 5, 5], False]], ["trendScale", [[99, 100], True]],
                         ["tickDigits", [[0, 2.5, 5]]], ["tickDigits", [[1200, 1300]]]])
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
        assert stat_list.better_sides(pid) == want, pid
    # against sense (owner list): speed and supersonic time rise with the rank, slow speed falls; time at zero boost
    # and demolitions taken have no side; fixed core, score and shots are higher in both playlists; behind the ball
    # rises in 2v2
    two, three = stat_list.better_sides(11), stat_list.better_sides(13)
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
        "movement.percent_high_air", "movement.percent_supersonic_speed", "movement.count_powerslide",
        "boost.count_stolen_small", "movement.percent_low_air"]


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
    """Both lists computed again from the stored values of the test owner (against `band` or own Champion)."""
    from backpost import stat_list
    pid = 11 if playlist == "2v2" else 13
    every = progress._stat_games(con, pid, progress.owner_id(con))
    rows, _ = progress._window(every, range_, hist.NOW.astimezone())
    values = stat_list.owner_match_values(con, [r["key"] for r in every])
    own_cell = stat_list.band_cell(pid, "champion")
    base_cell = stat_list.band_cell(pid, band or "champion")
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
        assert (m["state"], m["own_label"], m["base_label"], m["top"]) == ("ready", "Champion", "Champion", False), m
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
# and of the last 10 in own middle-half widths from the next rank's median: toward from above, away upward, toward from
# below, away downward, and a move of 0.05 width (under the floor)
SYN_STEPS = ((1.0, 0.2), (0.2, 1.0), (-1.5, -0.5), (-0.3, -0.9), (0.5, 0.45))


def _synthetic(pid=11, games=24):
    """The analysed games (`every`, the range `rows`) and their values (`by_match`) of a made-up owner who holds every
    listed stat in each game; Goals is a whole number in every game (3 before, 1 in the last 10)."""
    from backpost import stat_list
    own = stat_list.band_cell(pid, "champion")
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
    assert (m["state"], m["own_label"], m["base_label"], m["games"]) == ("ready", "Champion", "Champion", 24), m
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

    def cut(pid, band, path=None):
        cell = {k: dict(v) for k, v in real(pid, band, path).items()}
        if band == "champion":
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


def test_reading_ticks_few_dates_with_room_between():
    # The dates under the MMR line: the first reading, the first reading of a later day where there is room, the
    # last reading's day; never two labels nearer than `room` px, never one day twice
    body = """
const day = (d, h) => new Date(2026, 10, d, h).getTime();
// 3 readings over 3 weeks, then 40 readings a day for 4 days: one step of 10 px per reading
const times = [day(1, 20), day(8, 20), day(15, 20)];
for (const d of [20, 21, 22, 23]) for (let i = 0; i < 40; i++) times.push(day(d, 8) + i * 600000);
const x = i => i * 10;
const ticks = readingTicks(times, x, 120);
const one = readingTicks([day(5, 10), day(5, 11), day(5, 12)], x, 120);
console.log(JSON.stringify({ticks, days: ticks.map(i => new Date(times[i]).getDate()), one, none: readingTicks([], x, 1)}));
"""
    got = _run_scale(body)
    ticks = got["ticks"]
    assert ticks[0] == 0 and ticks[-1] == 162, got  # the first and the last reading
    assert all((b - a) * 10 >= 120 for a, b in zip(ticks, ticks[1:])), got
    assert len(set(got["days"])) == len(got["days"]), got
    # 8, 15 and 20 Nov lie too near the first label; the last day is named at the end of the line
    assert got["days"] == [1, 21, 22, 23] and ticks == [0, 43, 83, 162], got
    assert got["one"] == [0] and got["none"] == [], got


def test_fixtures_cover_every_state():
    data = spec()
    states = data["states"]
    assert all(st.get("part") in SURFACES for st in states.values())
    need = (
        # Progress: loading, a failed call, a refused answer, too few games, no game at all, each range, 3v3, a
        # range with no game, no rank, no replay, no change, long numbers, the default playlist
        "progress-loading", "progress-error", "progress-refused", "progress-empty", "progress-empty-none", "progress-90d",
        "progress-30d", "progress-last20", "progress-all", "progress-3v3", "progress-3v3-all", "progress-range-empty",
        "progress-no-rank", "progress-no-replay", "progress-flat", "progress-long", "progress-default-3v3",
        # Setup: loading, failed calls, every check ok, signed out, expired, problems, not run, running, long
        "setup-loading", "setup-error", "setup-all-ok", "setup-signed-out", "setup-expired",
        "setup-one-problem", "setup-several", "setup-config-broken", "setup-steam-only",
        "setup-not-run", "setup-running", "setup-run-on-visit", "setup-new-install", "setup-long")
    assert not [n for n in need if n not in states], f"progress-setup.fixtures.json lacks {[n for n in need if n not in states]}"
    # Progress: the calls and the two tablists
    assert states["progress-loading"]["calls"] == {"progress": [["2v2", "90d"]]}
    assert states["progress-default-3v3"]["calls"] == {"progress": [["3v3", "90d"]]}
    for name, rng, word in (("progress-30d", "30d", "30 days"), ("progress-last20", "last20", "Last 20 games")):
        then = states[name]["then"]
        assert then["calls"] == {"progress": [["2v2", rng]]} and then["selected"]["#pg-rng"] == word, name
    walked = states["progress-all"]["steps"]
    assert walked[1]["key"] == "ArrowLeft" and walked[1]["then"]["calls"] == {"progress": [["2v2", "90d"]]}
    assert states["progress-error"]["then"]["calls"] == {"progress": [["2v2", "90d"]]}, "Try again asks again"
    assert states["progress-empty"]["expect"]["#pg-empty"] == "Progress starts after 5 matches. Play 2 more games of Ranked 2v2."
    from backpost import progress as _progress
    assert states["progress-empty-none"]["expect"]["#pg-empty"] == (
        f"Progress starts after {_progress.MIN_GAMES} matches. "
        f"Play {_progress.MIN_GAMES} games of Ranked 2v2 and your trends show here.")
    assert states["progress-empty-none-download-on"]["expect"]["#pg-empty"] == (
        f"Progress starts after {_progress.MIN_GAMES} matches. "
        f"Play {_progress.MIN_GAMES} games of Ranked 2v2 and your trends show here. "
        "Games played without Backpost running count too.")
    for name in ("progress-empty", "progress-empty-none", "progress-empty-none-download-on"):
        assert states[name]["charts"] == 0 and states[name]["expect"]["#pg-body"] is None, name
    for name in ("progress-error", "progress-refused"):
        assert states[name]["expect"]["#pg-error"] == "Couldn't load progress." and states[name]["expect"]["#pg-empty"] is None, name
    none = states["progress-range-empty"]
    assert none["expect"]["#pg-range-empty"] == "No Ranked 2v2 games in the last 90 days. All time holds 207 games. Show all time"
    assert none["then"]["calls"] == {"progress": [["2v2", "all"]]} and none["then"]["charts"] == 3
    # edge cases: one MMR reading is no change; no goal-against cause reads "0 of 0"
    assert "One reading in the last 90 days" in states["progress-default-3v3"]["expect"]["#pg-rank"]
    assert states["progress-no-rank"]["expect"]["#pg-rank"] == "Rank No rank reading yet Backpost reads your MMR while Rocket League runs."
    # The goals-against card left: no answer carries goals_against and the page draws no #pg-goals
    assert "#pg-goals" in states["progress-90d"]["expect"] and states["progress-90d"]["expect"]["#pg-goals"] is None
    assert not [k for st in states.values() for k in (st.get("expect") or {}) if k.startswith("#pg-goals ")]
    assert not [k for k in data if k.startswith("pg") and isinstance(data[k], dict) and "goals_against" in data[k]]
    assert not re.search(r"\b0 of 0\b|\u00b10", json.dumps([s.get("expect") for s in states.values()], ensure_ascii=False))
    # the page fixtures are the engine's answers over the multi-month test database (tests/helpers_progress_page.py)
    for key in ("pg2_last20", "pg2_30d", "pg2_90d", "pg2_all", "pg3_last20", "pg3_30d", "pg3_90d", "pg3_all"):
        assert data[key]["range"] == key.split("_")[1] and data[key]["games"] > 0, key
    assert data["pg2_all"]["first"] == "2024-08-10" and len(data["pg2_all"]["activity"]["buckets"]) > 24
    # Setup: the summary line of each mix of levels
    summary = {name: states[name]["expect"]["#setup-summary"] for name in (
        "setup-all-ok", "setup-signed-out", "setup-expired", "setup-one-problem", "setup-several", "setup-not-run", "setup-running", "setup-long")}
    assert summary == {"setup-all-ok": "Ready 4 OK", "setup-signed-out": "Ready 3 OK",
                       "setup-expired": "Setup: 1 problem 3 OK",
                       "setup-one-problem": "Setup: 1 problem 3 OK", "setup-several": "Setup: 1 problem 1 OK",
                       "setup-not-run": None, "setup-running": "Checking… 2 of 4 done",
                       "setup-long": "Ready 4 OK"}, summary
    assert {st["checkRows"] for st in states.values() if "checkRows" in st} == {4}
    assert [i["name"] for i in data["checks_ok"]["items"]] == ["config", "stats_api", "replays", "replay_source"]
    # The live stats row in player words, with one Turn on; the file and the keys are in the row's tooltip
    assert states["setup-one-problem"]["expect"]["#check-list > :nth-child(2)"] == (
        "Live match stats Problem Live match stats are off in Rocket League. Close Rocket League, then press Turn on. "
        "Turn on"), "a failing check shows its text"
    assert not [k for st in states.values() for k, v in (st.get("expect") or {}).items()
                if k.startswith("#check-list") and "TAStatsAPI" in str(v)], "an ini name in a row text"
    # A new install shows no red where nothing is at fault; no replays yet is a quiet row
    new = states["setup-new-install"]
    assert new["expect"]["#check-list > :nth-child(3)"] == (
        "Replay folder None yet No replays yet. Save one in Rocket League, or turn on replay download in Settings.")
    assert "problem" not in new["tone"].values() and new["tone"]["#check-list > :nth-child(3)"] == "off", new["tone"]
    assert new["expect"]["#run-checks"] is None
    # Replay source row points to Settings when off or expired; no Epic account card on Setup
    assert states["setup-signed-out"]["expect"]["#check-list > :nth-child(4)"] == (
        "Replay source Off Replay download is off. Turn it on in Settings. Open Settings")
    assert states["setup-signed-out"]["expect"]["#replay-source-open"] == "Open Settings"
    assert states["setup-signed-out"]["expect"]["#epic-card"] is None
    assert states["setup-expired"]["expect"]["#check-list > :nth-child(4)"] == (
        "Replay source Problem Epic sign-in expired. Sign in again to get your replays. Open Settings")
    assert states["setup-expired"]["expect"]["#replay-source-open"] == "Open Settings"
    assert states["setup-all-ok"]["expect"]["#epic-card"] is None
    assert states["setup-all-ok"]["expect"]["#replay-source-open"] is None
    # a broken settings file switches the checks that need it off
    broken = states["setup-config-broken"]
    assert broken["expect"]["#setup-summary"] == "Setup: 1 problem" and broken["tone"]["#check-list > :nth-child(3)"] == "off"
    # No account yet: the config row is a warning, the Your account card lists the last match's players; a click
    # saves one (pick_account with its id) and the card shows the done line; a refusal keeps the list
    empty = states["setup-you-empty"]["expect"]
    assert empty["#setup-summary"] == "Ready, with 1 warning 1 OK" and empty["#you-list"] is None
    assert empty["#you-card"] == (
        "Your account Play a match and come back. "
        "Your name shows once live match stats are on or a replay is saved.")
    three = states["setup-you-three"]
    assert three["expect"]["#you-list > :nth-child(3)"] == "Rival (Epic)"  # Epic ids only
    # A PC with only the Steam version: one line, the engine's sentence, no checks and no cards
    steam_only = states["setup-steam-only"]
    assert steam_only["expect"]["#steam-only"] == "Backpost works with the Epic Games version of Rocket League only."
    assert all(steam_only["expect"][k] is None for k in ("#check-list", "#epic-card", "#you-card", "#setup-hotkeys-card"))
    assert three["steps"][0]["then"]["calls"] == {"pick_account": [["Epic:00000000000000000000000000000001"]],
                                                  "replays_status": [[]]}
    assert three["steps"][0]["then"]["expect"]["#you-list"] is None
    assert states["setup-you-refused"]["steps"][0]["then"]["tone"] == {"#you-msg": "problem"}
    # The replay source sentence is the Replay source check's own text
    assert data["signed_in"]["source"] == data["checks_ok"]["items"][3]["text"]
    # No Run checks button and no "Last run"; opening Setup runs the checks once
    visit = states["setup-run-on-visit"]
    assert visit["calls"] == {"run_checks": [[]]} and visit["expect"]["#run-checks"] is None
    assert visit["expect"]["#setup-summary"] == "Checking… 0 of 4 done"
    assert visit["steps"][0]["then"]["expect"]["#setup-summary"] == "Ready 4 OK"
    assert not [n for n, st in states.items() if st.get("part") == "setup" and (st.get("expect") or {}).get("#run-checks")]
    assert "Build table" not in json.dumps([st.get("expect") for st in states.values()])
    assert "HTTP 403" not in json.dumps([st.get("expect") for st in states.values()]), "a raw fetch error is expected on screen"
    # plain words in every expected text: no chevron, no middle dot, whole percents
    texts = " ".join(str(v) for st in states.values() for blk in [st, st.get("then") or {}, *[s.get("then") or {} for s in st.get("steps") or []]]
                     for v in (blk.get("expect") or {}).values() if v)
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
    assert (base["band"], base["own_band"], base["compare"]) == (None, "champion", "champion")
    assert base["moving"]["base_band"] == "champion" and base["moving"]["base_label"] == "Champion"
    for band, label in (("bronze", "Bronze"), ("ssl", "SSL"), ("grand-champion", "Grand Champ")):
        p = progress.progress(con, "2v2", "90d", now=hist.NOW, band=band)
        assert (p["band"], p["own_band"], p["compare"]) == (band, "champion", band)
        for key in ("rank", "record", "activity", "games", "sessions"):
            assert p[key] == base[key], key
        assert p["moving"]["base_band"] == band and p["moving"]["base_label"] == label and p["moving"]["top"] is False
        assert _rows_of(p["moving"]) == _moving_by_hand(con, "2v2", "90d", band=band)
        trend = progress.stat_trend(con, "2v2", "90d", sample_key, now=hist.NOW, band=band)
        assert trend["band"] == band and trend["bands"][0]["rank"] == label, trend["bands"]
        block = stat_views.band_position(con, "2v2", "90d", now=hist.NOW, band=band)
        assert block["band"] == label and block["state"] == "ready", block["band"]
    for same in ("champion", None, "nope", 7):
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
        assert (default["own"], default["base_band"], default["base_label"]) == ("champion", "champion", "Champion")
        assert _rows_of(default) == _moving_by_hand(con, "2v2", "90d", band="champion")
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
    assert (own["band"], own["band_position"]["band"]) == (None, "Champion")
    assert (picked["band"], picked["band_position"]["band"]) == ("bronze", "Bronze")
    key = stat_list.KEPT[0]
    assert api.progress_trend("2v2", "all", key)["bands"][0]["rank"] == "Champion"
    assert api.progress_trend("2v2", "all", key, "bronze")["bands"][0]["rank"] == "Bronze"


def test_compare_row_rows_thin_and_missing_bands(tmp_path, monkeypatch):
    """`bands`: the eight ranks in ladder order with the cell's replay count; under 50 replays a band has no numbers
    (its segment is off); 50 to 99 is thin (the count shows). A pick of a band with no numbers draws the page with no
    band. A playlist the band file does not cover (1v1) has no row."""
    import copy
    from backpost import rank_benchmarks, stat_list
    hist.build(tmp_path / brand.DB_NAME)
    con = db.connect(tmp_path / brand.DB_NAME)
    p = progress.progress(con, "3v3", "90d", now=hist.NOW)
    assert [b["key"] for b in p["bands"]] == list(rank_benchmarks.BAND_ORDER)
    assert [b["label"] for b in p["bands"]] == [rank_benchmarks.LABELS[b] for b in rank_benchmarks.BAND_ORDER]
    assert all(b["numbers"] and b["replays"] >= 100 for b in p["bands"]), p["bands"]
    data = copy.deepcopy(stat_list.baseline_data())
    data["playlists"]["13"]["bronze"]["n_replays"] = 62
    data["playlists"]["13"]["ssl"]["n_replays"] = 31
    monkeypatch.setattr(stat_list, "baseline_data", lambda path=None: data)
    q = progress.progress(con, "3v3", "90d", now=hist.NOW)
    rows = {b["key"]: b for b in q["bands"]}
    assert (rows["bronze"]["replays"], rows["bronze"]["numbers"]) == (62, True)
    assert (rows["ssl"]["replays"], rows["ssl"]["numbers"]) == (31, False)
    thin = progress.progress(con, "3v3", "90d", now=hist.NOW, band="bronze")
    assert thin["compare"] == "bronze"
    assert progress.stat_trend(con, "3v3", "90d", stat_list.KEPT[0], now=hist.NOW, band="bronze")["bands"][0]["rank"] == "Bronze"
    off = progress.progress(con, "3v3", "90d", now=hist.NOW, band="ssl")
    assert off["band"] == "ssl" and off["moving"]["state"] == "no_band"
    assert progress.progress(con, "1v1", "90d", now=hist.NOW)["bands"] == []
    con.close()


def test_1v1_answers_with_no_band_row_and_its_own_top_share(tmp_path):
    """1v1 on the playlist switch: the engine answers "1v1" (no band file cell: no compare row, no
    compare band); a 1v1 reading gives the "Top X%" line. The own band follows the threshold file's 1v1 floors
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
    assert (p["bands"], p["compare"], p["own_band"], p["band"]) == ([], None, own, None)
    assert own == "champion"  # the shipped file: the Champion floor 980 is under 1,000
    # 1,000 MMR in 1v1: between the Champion I floor (980, 0.462 %) and Champion II (1,040, 0.207 %), log-linear
    assert p["rank"]["value"] == 1000 and p["rank"]["top"]["text"] == "0.35", p["rank"]["top"]
    assert p["rank"]["top"]["floor"] is False and 0.207 < p["rank"]["top"]["share"] < 0.462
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
    # the MMR alone reads about 5.8 % (over the Champion II floor share of 4.958 %): the tier keeps it at 4.958 %
    assert rank_percentile.top_share(11, built["mmr_last"], today=hist.NOW.date()).share * 100 > 5.5
    assert p["rank"]["top"] == {"share": 4.958, "floor": False, "text": "5.0", "season": 23}, p["rank"]["top"]
    assert progress.progress(con, "2v2", "90d", now=hist.NOW, band="bronze")["rank"]["top"] == p["rank"]["top"]
    con.execute("DELETE FROM mmr WHERE playlist = 13")
    con.commit()
    assert progress.progress(con, "3v3", "90d", now=hist.NOW)["rank"]["top"] is None
    stale = tmp_path / "stale.json"
    table = _json.loads(rank_percentile.DEFAULT_TABLE_PATH.read_text(encoding="utf-8"))
    stale.write_text(_json.dumps({**table, "season_end": "2025-01-01"}), encoding="utf-8")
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
    assert record["rolling_n"] == 961 and len(record["rolling"]) == len(record["rolling_at"]) == progress.MAX_POINTS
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
    """A second progress() read hits no games/stat_values queries until a new game is inserted."""
    from backpost import stats_store
    hist.build(tmp_path / brand.DB_NAME)
    con = db.connect(tmp_path / brand.DB_NAME)
    progress._CACHE.clear()
    first = progress.progress(con, "2v2", "90d", now=hist.NOW)
    sqls: list[str] = []
    con.set_trace_callback(sqls.append)
    second = progress.progress(con, "2v2", "30d", now=hist.NOW)
    con.set_trace_callback(None)
    assert not any("FROM games" in s or "FROM stat_values" in s for s in sqls), sqls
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
