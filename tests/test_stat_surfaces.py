"""Tests of the stat surfaces through the registry."""
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import pytest
from backpost import app, brand, db, progress, site_stats, stat_list, stats_store
from backpost.metrics import METRICS
from conftest import SAMPLE


# --- stat surfaces ---
# every stored stat on the Progress page, the sheet, Home and Session, through the registry.
#
# - stat_list.owner_summary: the owner's stats of one game (the sheet, debrief.build `stats`) or of a run's games (the
#   mean per game; app.session_detail `stats`, read by Home's Last session card and the Session page): the default set
#   (stat_list.DEFAULT_KEYS, registered keys with their labels), every stat in its registry group.
# - stat_list.owner_stat_keys and Api.progress_stats: the Progress page's stat picker.
# - progress.stat_trend and Api.progress_trend: one stat of the owner per game over time in one playlist and range, with
#   the rolling 10-game mean; abandoned games and other playlists stay out.
# - progress.progress `rank` (the `mmr_log` card left; the Launch.log readings, db launchlog_queues, feed the rank
#   line); progress.rank_bands is the one seam for
#   the rank band overlay: None for the MMR line; the own band's middle half for a site-set stat.
# - The surfaces: tools/ui_stored_stats.mjs drives the built bundle (each state of the trend card, the MMR card, the sheet,
#   Home and Session stats, hostile labels, 1000 x 700).
OWNER = "Epic:fed" + "0" * 29  # made-up ids (no real Epic id in a test file)
OTHER = "Epic:fed" + "1" * 29
NOW = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _backup_root(tmp_path, monkeypatch):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))


def _game(con, n, *, playlist=11, days_ago=1.0, won=1, guid=None):
    played = (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%d %H-%M-%S")
    guid = guid or f"{n:08X}FA4E00000000000000000036"
    row = {m: 1.0 for m in METRICS}
    row.update(path=str(SAMPLE.with_name(f"surfaces-{n}.replay")), player_id=OWNER, played_at=played, playlist_id=playlist, team_size=2 if playlist == 11 else 3,
               duration_s=300.0, won=won, own_score=3, opp_score=1, active_seconds=290.0, match_guid=guid,
               game_key=f"guid:{guid}|{OWNER}#{n}")
    gid = db.insert_game(con, row)
    stats_store.write_stats(con, stats_store.match_key_for_game(con, gid),
                            [{"player": stats_store.MATCH_PLAYER, "key": stat_list.PLAY, "value": 300.0}],
                            site_stats.SOURCE, "v1")
    con.commit()
    return gid


def _stats(con, gid, values, *, source="subtr", player=OWNER, owner=True):
    key = stats_store.match_key_for_game(con, gid)
    rows = [{"player": player, "key": k, "value": float(v), "is_owner": owner, "team": 0, "name": "Owner"}
            for k, v in values.items()]
    stats_store.write_stats(con, key, rows, source, "v1")
    con.commit()


# --- owner_summary: the sheet, Home and Session -----------------------------------------------------------------

# the stats below are kept stats (stat_list.KEPT) from the parser's rows: powerslides (powerslide.press_count),
# small pads stolen (boost.small_pads_stolen) and boost stolen (boost.amount_stolen, 0-255 to the site's 0-100); a cut
# stat (goals) is stored and read by no answer.
SLIDES, SMALL, STOLEN = "movement.count_powerslide", "boost.count_stolen_small", "boost.amount_stolen"


def test_default_keys_are_site_keys_with_labels():
    for key in stat_list.DEFAULT_KEYS:
        assert key in stat_list.SHOWN and stat_list.SITE_STATS[key]["label"] not in ("", key), key


def test_owner_summary_one_game_and_the_mean_of_a_run(tmp_path):
    """only the site's key set, in its unit: the parser's small_pads_stolen shows as boost.count_stolen_small, its
    boost amount 0-255 as the site's 0-100; touch.touch_count, rush.count and a loose key stay off; a cut stat
    (goals) too."""
    con = db.connect(tmp_path / brand.DB_NAME)
    a, b, c = _game(con, 1), _game(con, 2), _game(con, 3)
    _stats(con, a, {"touch.touch_count": 30, "boost.small_pads_stolen": 1, "rush.count": 2, "loose_key": 0.5,
                    "boost.amount_stolen": 510, "core.goals": 2})
    _stats(con, b, {"touch.touch_count": 40, "boost.small_pads_stolen": 3, "powerslide.press_count": 4})
    # another player's row (its own source: a write replaces every row of its source): not the owner's
    _stats(con, b, {"amount_stolen": 99}, source="replay", player=OTHER, owner=False)
    one = stat_list.owner_summary(con, [a])
    assert one["games"] == 1
    assert one["default"] == [SMALL, STOLEN], "DEFAULT_KEYS order, held keys only"
    assert one["values"] == {SMALL: 1.0, STOLEN: 200.0}
    assert one["stats"][SMALL]["label"] == "Small pads stolen per 5 min"
    assert [g["key"] for g in one["groups"]] == ["boost"]
    run = stat_list.owner_summary(con, [a, b, c, a, "x", None])  # c holds nothing; a twice and bad ids count once
    assert run["games"] == 2
    assert run["values"][SMALL] == 2.0, "the mean per game over the games that hold it"
    assert run["counts"][SMALL] == 2 and run["counts"][SLIDES] == 1
    assert run["default"] == [SLIDES, SMALL, STOLEN]
    none = stat_list.owner_summary(con, [c])
    assert none == {"games": 0, "default": [], "groups": [], "stats": {}, "values": {}, "counts": {},
                    "baseline": {}, "baseline_label": None}
    assert json.dumps(run)
    con.close()


def test_session_stats_leave_abandoned_games_out(tmp_path):
    con = db.connect(tmp_path / brand.DB_NAME)
    a, b = _game(con, 1), _game(con, 2)
    _stats(con, a, {"powerslide.press_count": 10})
    _stats(con, b, {"powerslide.press_count": 50})
    games = [{"id": a}, {"id": b}]
    assert app._session_stats(con, games, set())["values"][SLIDES] == 30.0
    assert app._session_stats(con, games, {b})["values"][SLIDES] == 10.0
    con.close()


def _broken_read(*_a, **_k):
    raise sqlite3.DatabaseError("database disk image is malformed")


def test_session_stats_read_failure_costs_only_the_stats(tmp_path, monkeypatch, capsys):
    """A failed stats read: the Session payload (and Home's card, the same answer) still loads, `stats` is the error
    marker, and the error is logged with the exception."""
    con = db.connect(tmp_path / brand.DB_NAME)
    gid = _game(con, 1)
    monkeypatch.setattr(stat_list, "owner_summary", _broken_read)
    assert app._session_stats(con, [{"id": gid}], set()) == {"error": True}
    out = capsys.readouterr().out
    assert "session stats read" in out and "DatabaseError: database disk image is malformed" in out, out
    con.close()


# --- the mean counts the games that hold the stat; the card waits for its stat rows -------------------------
# owner_summary's `games` (N) counts the games that hold any stat, `counts` (K) the games that hold each one, and a
# value is the average over those K matches: a tile whose K is under N says "Average of K of N matches" (StatSummary.tsx). The
# Session answer's `stats` (also Home's Last session) carries `fill` {n, m, filling} while fewer games hold stat rows
# than can hold them (the usual card's rule, app._stats_fill): the page keeps asking while `filling`.

def _run(con, start, end, state="ready") -> int:
    sid = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                      (start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds"), state)).lastrowid
    con.commit()
    return sid


def test_mean_counts_the_games_that_hold_the_stat(tmp_path, monkeypatch):
    from backpost import epic
    monkeypatch.setattr(epic, "signed_in", lambda: True)
    con = db.connect(tmp_path / brand.DB_NAME)
    end = NOW - timedelta(minutes=1)  # the run ended a minute ago
    sid = _run(con, NOW - timedelta(hours=2), end)
    a, b, c = (_game(con, n, days_ago=(100 - 10 * n) / 1440) for n in (1, 2, 3))  # 90, 80, 70 minutes ago
    _stats(con, a, {"powerslide.press_count": 2, "boost.small_pads_stolen": 1})
    _stats(con, b, {"powerslide.press_count": 4, "boost.small_pads_stolen": 3})
    _stats(con, c, {"boost.small_pads_stolen": 2})  # c holds a stat, but no powerslides
    reports = tmp_path / "reports"
    page = app.session_detail(con, sid, reports, now=NOW)
    stats = page["stats"]
    assert stats["games"] == 3 and stats["counts"][SLIDES] == 2 and stats["counts"][SMALL] == 3
    assert stats["values"][SLIDES] == 3.0, "the mean over the 2 games that hold powerslides, not over 3"
    assert stats["values"][SMALL] == 2.0
    assert "fill" not in stats, "every game that can hold stat rows holds them: no fill"
    # a fourth game whose stat rows are still to come: the card waits while the rows may come
    _game(con, 4, days_ago=60 / 1440)
    soon = app.session_detail(con, sid, reports, now=NOW)["stats"]
    assert soon["fill"] == {"n": 3, "m": 4, "filling": True}
    assert soon["games"] == 3 and soon["values"][SLIDES] == 3.0
    late = app.session_detail(con, sid, reports, now=end + timedelta(seconds=app.STATS_FILL_S + 1))["stats"]
    assert late["fill"] == {"n": 3, "m": 4, "filling": False}, "no more rows can come: the count stays, no wait"
    # Home's Last session reads the same answer (Api.session)
    con.close()
    api = app.Api(SimpleNamespace(), reports, tmp_path / "config.yaml")
    home = api.session(sid)
    assert home["ok"] and home["stats"]["counts"][SLIDES] == 2 and home["stats"]["games"] == 3
    assert home["stats"]["fill"]["m"] == 4


# --- thin band cells --------------------------------------------------------------------------------------
# A band cell's medians rest on its replay count (`n_replays` of site_baseline.json). Under stat_list.MARK_REPLAYS
# (500) every answer that carries a band value carries the count with it (the surfaces show "250 replays" beside it:
# StatSummary's legend, MatchViewAll's baseline line, the Progress cards); under rank_benchmarks.THIN_REPLAYS (50) no
# value is sent at all (stat_list.band_cell is empty, as for a band the file lacks).

MEDIAN = {11: 3.0, 13: 5.0}  # powerslides of every cell of the playlist; the supersonic share 100 times that


def _thin_baseline(tmp_path, monkeypatch, cells: dict) -> Path:
    """A baseline file of {playlist: {band: replays}}, each cell with powerslides and the supersonic share
    (MEDIAN; two kept stats, the second a Progress card)."""
    def cell(n, v):
        return {"n_replays": n, "stats": {k: {"median": m, "p25": m - 1, "p75": m + 1, "n": n * 4}
                                          for k, m in ((SLIDES, v), ("movement.percent_supersonic_speed", v * 100))}}
    path = tmp_path / "thin-baseline.json"
    before = path.stat() if path.exists() else None
    path.write_text(json.dumps({"built_at": "2026-11-26T00:00:00+00:00",
                                "replay_dates": {"from": "2024-06-02", "to": "2026-04-26"},
                                "playlists": {str(pl): {band: cell(n, MEDIAN[pl]) for band, n in bands.items()}
                                              for pl, bands in cells.items()}}), encoding="utf-8")
    if before:
        # The baseline cache key is the file's mtime alone; an NTFS rewrite inside one clock tick keeps the old
        # mtime, so a rewrite sets the later mtime (one second on) that a real later write has
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    return path


def test_thin_band_cell_under_500_carries_its_replay_count_with_its_value(tmp_path, monkeypatch):
    from backpost import stat_views
    con = db.connect(tmp_path / brand.DB_NAME)
    gid = _game(con, 1)  # ranked 2v2, no rank reading: the own band is Champion
    _stats(con, gid, {"powerslide.press_count": 4})
    # the shipped file: Champion 2v2 holds MARK_REPLAYS replays or more, so no answer carries a count
    full = stat_list.band_baseline(con, 11)
    assert full["n_replays"] >= stat_list.MARK_REPLAYS and full["replays"] is None
    assert "baseline_replays" not in stat_list.owner_summary(con, [gid])
    # exactly 500 replays: no mark
    _thin_baseline(tmp_path, monkeypatch, {11: {"champion": 500}})
    at_limit = stat_list.band_baseline(con, 11)
    assert (at_limit["n_replays"], at_limit["replays"]) == (500, None)
    assert "baseline_replays" not in stat_list.owner_summary(con, [gid])
    # 499 replays, the last count under the limit: carries its count
    _thin_baseline(tmp_path, monkeypatch, {11: {"champion": 499}})
    base = stat_list.band_baseline(con, 11)
    assert base["values"] == {SLIDES: 3.0, "movement.percent_supersonic_speed": 300.0}
    assert (base["n_replays"], base["replays"]) == (499, 499)
    summary = stat_list.owner_summary(con, [gid])  # Home, Session and the sheet
    assert summary["baseline"] == {SLIDES: 3.0} and summary["baseline_replays"] == 499
    assert summary["baseline_label"] == "Champion · 2v2 median"
    table = stat_list.match_stat_list(con, gid)  # the match view's All stats
    assert table["baseline"] == {SLIDES: 3.0} and table["baseline_replays"] == 499
    block = stat_views.band_position(con, "2v2", "all", now=NOW)  # Progress (Comparison to peers)
    assert block["band"] == "Champion" and block["replays"] == 499
    page = progress.progress(con, "2v2", "all", now=NOW)
    assert page["compare"] == "champion" and "stats" not in page
    con.close()


def test_thin_band_cell_under_50_gives_no_value(tmp_path, monkeypatch):
    from backpost import benchmarks, stat_views
    con = db.connect(tmp_path / brand.DB_NAME)
    gid = _game(con, 1, playlist=13)  # ranked 3v3, own band Champion
    _stats(con, gid, {"powerslide.press_count": 4})
    _thin_baseline(tmp_path, monkeypatch, {13: {"champion": 42, "grand-champion": 60}, 11: {"champion": 49,
                                                                                            "grand-champion": 50}})
    assert stat_list.band_cell(13, "champion") == {} and benchmarks.band_values(13, "champion") == {}
    assert stat_list.band_replays(13, "champion") == 42, "the count stays readable; the value is not sent"
    assert stat_list.band_baseline(con, 13) is None
    summary = stat_list.owner_summary(con, [gid])
    assert summary["baseline"] == {} and summary["baseline_label"] is None and "baseline_replays" not in summary
    table = stat_list.match_stat_list(con, gid)
    assert table["baseline"] == {} and table["baseline_label"] is None and "baseline_replays" not in table
    assert stat_views.band_position(con, "3v3", "all", now=NOW)["state"] == "no_band"
    page = progress.progress(con, "3v3", "all", now=NOW)
    assert "stats" not in page and "reference_label" not in page
    assert progress.rank_bands(con, 13, SLIDES) is None
    # 49 replays: hidden; exactly 50: shown, with its count (Session reads the same cells)
    assert stat_list.band_cell(11, "champion") == {}
    from backpost import rank_benchmarks
    monkeypatch.setattr(rank_benchmarks, "current_rank", lambda con, pl, player_id=None: (1500, 19, 1))
    own, cell = stat_views._picked_band(con, "2v2")
    assert own["key"] == "grand-champion" and own["n_replays"] == 50 and cell[SLIDES]["median"] == 3.0
    con.close()


def test_thin_band_cells_in_the_shipped_file():
    """The shipped file is the grown pull s20261126t208 (1v1 from s20261127t216): no cell under THIN_REPLAYS,
    29 exact steps (only 3v3 grand-champion-3 left out under 500 games), and the expected GC I numbers."""
    from backpost import rank_benchmarks
    data = stat_list.baseline_data(stat_list.BASELINE_FILE)
    assert data["pull_id"] == "s20261126t208" and data["pull_ids"] == {"10": "s20261127t216"}
    counts = {(pl, band): cell["n_replays"] for pl, bands in data["playlists"].items() for band, cell in bands.items()}
    assert counts and min(counts.values()) >= rank_benchmarks.THIN_REPLAYS, sorted(counts.items(), key=lambda i: i[1])
    marked = {k: n for k, n in counts.items() if n < stat_list.MARK_REPLAYS}
    assert marked == {("10", "bronze"): 200, ("11", "bronze"): 433,
                      ("13", "bronze"): 186, ("13", "silver"): 462,
                      ("13", "ssl"): 237}, marked
    steps = {(pl, band): n for (pl, band), n in counts.items() if band in rank_benchmarks.STEP_ORDER}
    assert len(steps) == 29
    assert ("13", "grand-champion-3") not in steps
    assert steps[("13", "platinum-1")] == 966
    assert steps[("11", "grand-champion-1")] == 1861
    assert steps[("13", "grand-champion-1")] == 1886
    gc1_2v2 = data["playlists"]["11"]["grand-champion-1"]["stats"]
    gc1_3v3 = data["playlists"]["13"]["grand-champion-1"]["stats"]
    assert gc1_2v2["boost.amount_stolen"]["n"] == 4796
    assert gc1_3v3["boost.amount_stolen"]["n"] == 5367
    assert round(gc1_2v2["boost.amount_stolen"]["median"]) == 452
    assert round(gc1_2v2["positioning.avg_distance_to_ball_no_possession"]["median"] * 0.01, 1) == 25.2
    assert round(gc1_3v3["boost.amount_stolen"]["median"]) == 430


# --- Home and the Session rows read the stored overtime ------------------------------------------------------

def test_stored_column_without_debrief_file(tmp_path, monkeypatch):
    """The Session rows and Home's card read games.overtime (db step 9) through
    matches.list_overtime; the published debrief is read only for a row not filled yet."""
    from backpost import epic, matches
    monkeypatch.setattr(epic, "signed_in", lambda: True)
    con = db.connect(tmp_path / brand.DB_NAME)
    sid = _run(con, NOW - timedelta(hours=2), NOW - timedelta(minutes=1))
    stored = _game(con, 1, days_ago=80 / 1440)
    unfilled = _game(con, 2, days_ago=70 / 1440)
    con.execute("UPDATE games SET overtime = 1, length_s = 385 WHERE id = ?", (stored,))
    con.commit()
    reports = tmp_path / "reports"
    (reports / "debrief").mkdir(parents=True)
    (reports / "debrief" / f"{unfilled}.json").write_text(json.dumps({"result": {"overtime": True}}), encoding="utf-8")
    assert not (reports / "debrief" / f"{stored}.json").exists()
    reads = []
    real = matches.published_overtime
    monkeypatch.setattr(matches, "published_overtime", lambda r, gid: reads.append(gid) or real(r, gid))
    rows = {c["game_id"]: c["overtime"] for c in app.session_detail(con, sid, reports, now=NOW)["cards"]}
    assert rows == {stored: True, unfilled: True}
    assert reads == [unfilled], "the stored row reads no file; the unfilled row falls back to its debrief"
    con.close()
    reads.clear()
    api = app.Api(SimpleNamespace(), reports, tmp_path / "config.yaml")
    latest = api.latest_report()["latest"]
    assert latest["game_id"] == unfilled and latest["overtime"] is True and reads == [unfilled]
    reads.clear()
    assert api._latest_card(stored)["overtime"] is True and reads == [], "Home's card: the stored column, no file"


# --- the picker and the trend -----------------------------------------------------------------------------------

def test_owner_stat_keys_lists_every_owner_key_with_its_match_count(tmp_path):
    con = db.connect(tmp_path / brand.DB_NAME)
    empty = stat_list.owner_stat_keys(con)
    assert {k: v for k, v in empty.items() if k != "rows"} == {
        "ok": True, "playlist": None, "default": [], "groups": [], "stats": {}}
    assert [r["key"] for r in empty["rows"]] == list(stat_list.KEPT)
    assert all(r["n"] == 0 and r["last"] is None and r["before"] is None and r["change"] is None
               and r["side"] is None and r["series"] == [] for r in empty["rows"])
    a, b = _game(con, 1), _game(con, 2)
    _stats(con, a, {"powerslide.press_count": 3, "boost.small_pads_stolen": 1, "touch.touch_count": 30,
                    "core.goals": 1})
    _stats(con, b, {"powerslide.press_count": 4})
    _stats(con, b, {"amount_stolen": 1}, source="replay", player=OTHER, owner=False)
    got = stat_list.owner_stat_keys(con)
    assert set(got["stats"]) == {SLIDES, SMALL}, "no touch.touch_count: no site key; no goals: no kept stat"
    assert got["stats"][SLIDES]["n"] == 2 and got["stats"][SMALL]["n"] == 1
    # The picker's quick buttons are the first five of KEPT (stat_list.quick_keys) the owner holds
    assert got["default"] == [k for k in stat_list.quick_keys() if k in got["stats"]] == [SLIDES, SMALL]
    assert [g["key"] for g in got["groups"]] == ["boost", "movement"]
    con.close()


def test_stat_trend_per_playlist_and_range_with_the_rolling_mean(tmp_path):
    con = db.connect(tmp_path / brand.DB_NAME)
    ids = []
    for i in range(25):  # 25 games of 2v2, one per day, oldest first; the value is the game's number
        gid = _game(con, i + 1, days_ago=40 - i, won=i % 2)
        _stats(con, gid, {"powerslide.press_count": i + 1})
        ids.append(gid)
    three = _game(con, 100, playlist=13, days_ago=2)
    _stats(con, three, {"powerslide.press_count": 500})
    con.execute("INSERT INTO matches (match_guid, game_id, outcome) VALUES (?, ?, 'abandoned')", ("ABANDONED", ids[-1]))
    con.commit()
    got = progress.stat_trend(con, "2v2", "all", SLIDES, now=NOW)
    assert got["ok"] and got["key"] == SLIDES and got["info"]["label"] == "Powerslides per 5 min"
    assert got["n"] == 24 and got["total"] == 24, "the abandoned game and the 3v3 game stay out"
    values = [p[1] for p in got["points"]]
    assert values == [float(v) for v in range(1, 25)]
    assert [p[2] for p in got["points"]][:2] == [False, True]
    assert got["points"] == sorted(got["points"], key=lambda p: p[0])
    # 24 values: the line settles (starts once 10 values are in the window)
    assert len(got["rolling"]) == 15 and got["rolling"][-1][1] == round(sum(range(15, 25)) / 10, 2)
    assert got["recent"] == round(sum(range(15, 25)) / 10, 4) and got["mean"] == 12.5
    last20 = progress.stat_trend(con, "2v2", "last20", SLIDES, now=NOW)
    assert last20["games"] == 20 and last20["n"] == 20
    d30 = progress.stat_trend(con, "2v2", "30d", SLIDES, now=NOW)
    assert all(p[1] >= 11 for p in d30["points"]) and d30["n"] < 24
    three_v = progress.stat_trend(con, "3v3", "all", SLIDES, now=NOW)
    assert [p[1] for p in three_v["points"]] == [500.0]
    nothing = progress.stat_trend(con, "2v2", "all", "never.stored", now=NOW)
    assert nothing["n"] == 0 and nothing["points"] == [] and nothing["recent"] is None and nothing["first"] is None
    assert nothing["info"]["label"] == "never.stored"
    hidden = progress.stat_trend(con, "2v2", "all", "touch.touch_count", now=NOW)
    assert hidden["n"] == 0 and hidden["bands"] is None, "a key with no site key draws nothing"
    odd = progress.stat_trend(con, "9v9", "weird", SLIDES, now=NOW)
    assert odd["playlist"] == "2v2" and odd["range"] == progress.DEFAULT_RANGE
    # the own band's 10-game-mean middle half of the shipped baseline (no rank reading: Champion), in the display unit
    cell = stat_list.band_cell(11, "champion", averages=True)[SLIDES]
    assert got["bands"] == [{"label": "Champion middle half", "rank": "Champion", "lo": cell["p25"], "hi": cell["p75"]}]
    assert json.dumps(got)
    con.close()


def test_stat_trend_prefers_the_replay_source(tmp_path):
    con = db.connect(tmp_path / brand.DB_NAME)
    gid = _game(con, 1)
    _stats(con, gid, {"boost.amount_stolen": 255}, source="subtr")
    _stats(con, gid, {"amount_stolen": 7}, source="replay")
    got = progress.stat_trend(con, "2v2", "all", STOLEN, now=NOW)
    assert [p[1] for p in got["points"]] == [7.0]
    con.close()


def _queue(con, n, when, mmr, *, playlist=11, before_party=None):
    """One run of the game: its log opens 5 minutes before the queue start at `when`, and the match starts 2 minutes
    after it. The log gives raw values: 20 times the raw value plus 100 is the MMR the game shows."""
    raw, opened = (mmr - 100) / 20, when - timedelta(minutes=5)
    con.execute("INSERT INTO launchlog_queues (log_key, line_no, playlist, log_file, log_seconds, queued_at, regions, "
                "playlists, mmr_raw, mmr_shown, pre_divide_mmr, read_at) VALUES (?, 420, ?, 'Launch.log', 300.0, ?, "
                "'USE1', ?, ?, ?, ?, ?)",
                (opened.astimezone().replace(tzinfo=None).isoformat(timespec="seconds"), playlist, when.isoformat(),
                 str(playlist), raw, mmr, raw if before_party is None else (before_party - 100) / 20, NOW.isoformat()))
    db.insert_match(con, f"{n:08X}FA4E00000000000000000099", (when + timedelta(minutes=8)).isoformat(), "2v2", playlist,
                    3, 1, 1, "win", "rules", OWNER, started_at=(when + timedelta(minutes=2)).isoformat())
    con.commit()


def test_one_mmr_number_the_launch_log_feeds_the_rank_line(tmp_path):
    """The Progress answer holds one MMR: no `mmr_log` ("MMR at queue")
    block; the Launch.log queue readings stay stored and feed the Rank line, its newest value and its change."""
    con = db.connect(tmp_path / brand.DB_NAME)
    for i in range(6):
        _game(con, i + 1, days_ago=5 - i)
    for i, (days, mmr) in enumerate([(200, 1100.4), (3, 1300.2), (1, 1323.6)]):
        _queue(con, i, NOW - timedelta(days=days), mmr)
    _queue(con, 9, NOW - timedelta(hours=1), 1300, playlist=13)
    page = progress.progress(con, "2v2", "30d", now=NOW)
    assert "mmr_log" not in page and "mmr_log" not in progress.empty("2v2", "30d")
    got = page["rank"]
    assert got["value"] == 1324 and got["readings"] == 2 and got["delta"] == 24
    assert [v for _, v in got["series"]] == [1300, 1324]
    every = progress.progress(con, "2v2", "all", now=NOW)["rank"]
    assert [v for _, v in every["series"]] == [1100, 1300, 1324]
    # the 200-day-old reading lies before the season 24 start: series keeps it, delta and readings count from the start
    assert every["season_start"] is not None and every["readings"] == 2 and every["delta"] == 24
    assert progress.rank_bands(con, 11, "mmr") is None
    # the stored readings stay: the app only stops drawing the card
    assert con.execute("SELECT COUNT(*) FROM launchlog_queues").fetchone()[0] == 4
    con.close()


def test_a_party_leaders_mmr_stays_off_the_rank_line(tmp_path):
    """The launch log gives the party leader's MMR and does not say who leads. A party's row (its pre-divide value
    differs) is not on the Rank line and moves neither its value nor its change; a solo queue's row is."""
    con = db.connect(tmp_path / brand.DB_NAME)
    for i in range(6):
        _game(con, i + 1, days_ago=5 - i)
    for i, (days, mmr, before_party) in enumerate([(4, 1300, 1300), (2, 1320, 1320), (1, 2000, 3220)]):
        _queue(con, i, NOW - timedelta(days=days), mmr, before_party=before_party)
    rank = progress.progress(con, "2v2", "30d", now=NOW)["rank"]
    assert [v for _, v in rank["series"]] == [1300, 1320]
    assert (rank["value"], rank["delta"], rank["readings"]) == (1320, 20, 2)
    con.close()


def test_api_progress_stats_and_trend_read_only(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    con = db.connect(root / brand.DB_NAME)
    gid = _game(con, 1)
    _stats(con, gid, {"powerslide.press_count": 33})
    con.close()
    api = app.Api(SimpleNamespace(), root / "reports", root / "config.yaml")
    assert api.progress_stats()["stats"][SLIDES]["n"] == 1
    got = api.progress_trend("2v2", "all", SLIDES)
    assert got["ok"] and [p[1] for p in got["points"]] == [33.0]
    assert api.progress_trend("2v2", "all", "'; DROP TABLE stat_values; --")["n"] == 0
    assert api.progress_trend("2v2", "all", None)["key"] == ""
    empty = app.Api(SimpleNamespace(), tmp_path / "none" / "reports", tmp_path / "none" / "config.yaml")
    assert empty.progress_stats() == {"ok": True, "playlist": None, "default": [], "groups": [], "stats": {}}
    assert empty.progress_trend("2v2", "90d", SLIDES) == {"ok": False, "error": "No matches yet."}
