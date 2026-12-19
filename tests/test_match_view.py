"""Tests of the match view: surface, engine side and position map."""
import json
import re
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
import pytest
from backpost import app, brand, db, matches, stat_list, stats_store
from backpost.metrics import METRICS
from conftest import SAMPLE


REPO = Path(__file__).resolve().parents[1]


def read(path):
    data = path.read_bytes()
    assert b"\r" not in data, f"{path.relative_to(REPO)} has CR line endings"
    return data.decode("utf-8")


def spec():
    return json.loads(read(REPO / "ui" / "smoke" / "match-view.fixtures.json"))


def test_charts_are_echarts_parts_drawn_inside_the_surface():
    """The charts, the position map and their words as drawn: the boost, positioning and speed states of
    test_match_view_slow.py (test_surface_renders_data_as_react_text), the ramp and the map: test_ramp_* and
    tools/ui_heat.mjs (test_browser_heat). Kept here: the engine's bins and the one pinned ECharts the bundle ships."""
    from backpost import report_fmt
    # the bins stay the engine's (shared with the old report page and the playback goldens)
    assert (report_fmt.X_BINS, report_fmt.Y_BINS) == (12, 16)
    package = json.loads(read(REPO / "ui" / "package.json"))
    assert re.fullmatch(r"\d+\.\d+\.\d+", package["dependencies"]["echarts"]), "echarts is not pinned to one version"
    lock = json.loads(read(REPO / "ui" / "package-lock.json"))
    assert lock["packages"]["node_modules/echarts"]["version"] == package["dependencies"]["echarts"]
    assert "node_modules/zrender" in lock["packages"]


def test_match_fixture_agrees_with_the_engine_table_and_zero_boost_spans():
    from backpost import report_data

    data = spec()
    full = data["full"]
    assert [r["key"] for r in full["table"]["rows"]] == list(matches.TABLE_KEYS)
    first = next(p for p in full["flow"]["players"] if not p["own"] and p["team"] == full["hero"]["team"])
    picked = data["states"]["flow-player"]["steps"][1]["then"]
    assert picked["expect"]["#ov-other"] == first["name"]
    assert int(picked["attr"]["#ov-flow"]["data-zero"]) == len(report_data._zero_spans(first["series"]))


def test_the_fixture_generator_writes_the_committed_fixture(tmp_path):
    """E1 fix: a rerun of ui/smoke/match-view.fixtures.gen.mjs (node, no window) writes the committed fixture: the full
    answer's table in the KEPT order. The copy runs in tmp_path, so the repository file is not touched."""
    script = tmp_path / "match-view.fixtures.gen.mjs"
    shutil.copyfile(REPO / "ui" / "smoke" / "match-view.fixtures.gen.mjs", script)
    subprocess.run([shutil.which("node") or "node", str(script)], check=True, capture_output=True, timeout=60)
    written = (tmp_path / "match-view.fixtures.json").read_text(encoding="utf-8")
    assert written == read(REPO / "ui" / "smoke" / "match-view.fixtures.json")
    assert [r["key"] for r in json.loads(written)["full"]["table"]["rows"]] == list(stat_list.KEPT)


# --- match surfaces ---
# The engine side of the three new match surfaces.
#
# - All stats: backpost/stat_list.py match_stat_list and Api.match_stats list every stored stat (db stat_values)
#   of one match, read-only, one value per player and key, with the registry's words
#   or the module and the key's own name for a key the registry does not list; players in the order owner,
#   team-mates, opponents, team rows (no match row; the match length is the hero's "m:ss played", which the
#   match page no longer draws).
# - detail_state: matches.match_detail carries `detail_reason` (matches.detail_reason) for an unavailable detail.
# - The surfaces themselves: tools/ui_match_surfaces.mjs drives the built bundle (lost match on Home, Matches, Session; pending,
#   unavailable and ready detail; the All stats tab with several hundred rows; hostile strings; 1000 x 700).
ROOT = Path(__file__).resolve().parents[1]
GUID = "841552A0FA4E0000CBF2BAC00C99D2E5"
OWNER = "Epic:mva" + "0" * 29  # made-up ids (no real Epic id in a test file)
MATE = "Epic:mva" + "1" * 29
OPP = "Steam:7656119800000000"
HOSTILE_NAME = '<img src=x onerror="window.__injected=1">'


@pytest.fixture(autouse=True)
def _backup_root(tmp_path, monkeypatch):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))


def _game(con, path, guid=GUID, n=1):
    row = {m: 1.0 for m in METRICS}
    row.update(path=str(path), player_id=OWNER, played_at=f"2026-11-15 2{n}-00-00", playlist_id=13, team_size=3,
               duration_s=300.0, won=1, own_score=3, opp_score=1, active_seconds=290.0, match_guid=guid,
               game_key=f"guid:{guid}|{OWNER}#{n}")
    gid = db.insert_game(con, row)
    con.commit()
    return gid


def _seed(con, path, n_subtr=300):
    """One game with stat rows: the owner (replay + subtr + site_aligned; the replay row of 'goals' and a subtr one of
    the same site key), a team-mate, an opponent with a hostile name, both team rows and the match row. The subtr rows
    without a site pair (touch.stat_NNN, rush.count, ...) never reach the list."""
    gid = _game(con, path)
    key = stats_store.match_key_for_game(con, gid)
    owner = [{"player": OWNER, "key": "goals", "value": 2.0, "is_owner": True, "team": 0, "name": "Owner"},
             {"player": OWNER, "key": "shooting_percentage", "value": 66.66, "is_owner": True, "team": 0, "name": "Owner"}]
    stats_store.write_stats(con, key, owner, "replay", "v1")
    subtr = [{"player": OWNER, "key": "core.goals", "value": 9.0, "is_owner": True, "team": 0, "name": "Owner"},
             {"player": OWNER, "key": "boost.amount_collected", "value": 510.0, "is_owner": True, "team": 0,
              "name": "Owner"}]
    subtr += [{"player": OWNER, "key": f"touch.stat_{i:03d}", "value": float(i) + 0.25, "is_owner": True, "team": 0,
               "name": "Owner"} for i in range(n_subtr)]
    subtr += [{"player": OWNER, "key": "boost.labeled_amounts[activity=active,pad_size=big]", "value": 1234.5,
               "is_owner": True, "team": 0, "name": "Owner"},
              {"player": OWNER, "key": "rush.count", "value": 3.0, "is_owner": True, "team": 0, "name": "Owner"},
              {"player": MATE, "key": "demo.demos_inflicted", "value": 1.0, "team": 0, "name": "zed mate"},
              {"player": OPP, "key": "core.saves", "value": 4.0, "team": 1, "name": HOSTILE_NAME},
              {"player": "team:0", "key": "core.goals", "value": 3.0, "team": 0},
              {"player": "team:1", "key": "core.goals", "value": 1.0, "team": 1},
              {"player": stats_store.MATCH_PLAYER, "key": "core.length", "value": 300.0}]
    # Kept stats of every row (the list holds kept stats only): boost stolen, small pads stolen, powerslides
    subtr += [{"player": OWNER, "key": "boost.amount_stolen", "value": 255.0, "is_owner": True, "team": 0,
               "name": "Owner"},
              {"player": MATE, "key": "boost.small_pads_stolen", "value": 2.0, "team": 0, "name": "zed mate"},
              {"player": OPP, "key": "powerslide.press_count", "value": 40.0, "team": 1, "name": HOSTILE_NAME},
              {"player": "team:0", "key": "powerslide.press_count", "value": 90.0, "team": 0},
              {"player": "team:1", "key": "powerslide.press_count", "value": 70.0, "team": 1}]
    stats_store.write_stats(con, key, subtr, "subtr", "v2")
    stats_store.write_stats(con, key, [
        {"player": OWNER, "key": "positioning.percent_most_back", "value": 51.5, "is_owner": True, "team": 0,
         "name": "Owner"},
        {"player": stats_store.MATCH_PLAYER, "key": "play_duration", "value": 300.0}], "site_aligned", "v1")
    con.commit()
    return gid


def test_stat_list_lists_the_site_set_with_its_words(tmp_path):
    con = db.connect(tmp_path / brand.DB_NAME)
    gid = _seed(con, SAMPLE)
    con.close()
    ro = db.connect_readonly(tmp_path / brand.DB_NAME, timeout=2.0)  # The page reads read-only
    got = stat_list.match_stat_list(ro, gid)
    ro.close()
    assert got["ok"] is True and got["game_id"] == gid
    # players: owner, team-mate, opponent, own team row, other team row (no match row)
    assert [(p["id"], p["kind"]) for p in got["players"]] == [
        (OWNER, "player"), (MATE, "player"), (OPP, "player"), ("team:0", "team"), ("team:1", "team")]
    assert [p["name"] for p in got["players"]] == ["Owner", "zed mate", HOSTILE_NAME, "Blue team", "Orange team"]
    assert got["players"][0]["owner"] is True and not any(p["owner"] for p in got["players"][1:])
    mine = got["values"][OWNER]
    # The kept stats only (goals, shooting %, boost collected, furthest back are stored and cut)
    assert set(mine) == {"boost.amount_stolen"}, sorted(mine)
    assert round(mine["boost.amount_stolen"], 4) == 100.0, "boost 0-255 -> the site's 0-100"
    # The stored play time is the bcpm base above, not a "Play time" row on a Match chip (a third match length)
    assert stats_store.MATCH_PLAYER not in got["values"] and stat_list.PLAY not in got["stats"], sorted(got["values"])
    assert got["values"][MATE] == {"boost.count_stolen_small": 2.0}
    assert got["values"][OPP] == {"movement.count_powerslide": 40.0}
    assert got["stats"]["boost.amount_stolen"] == {"label": "Boost stolen", "short": "Boost stolen",
                                                   "unit": "", "scale": 1.0, "precision": 0, "group": "boost"}
    assert set(got["stats"]) <= set(stat_list.KEPT)
    assert [g["key"] for g in got["groups"]] == ["boost", "movement"]
    assert json.dumps(got)  # plain JSON for the bridge


def test_stat_list_refuses_and_answers_empty(tmp_path):
    con = db.connect(tmp_path / brand.DB_NAME)
    gid = _game(con, SAMPLE)
    assert stat_list.match_stat_list(con, gid) == {"ok": True, "game_id": gid, "players": [], "groups": [],
                                                   "stats": {}, "values": {}, "baseline": {},
                                                   "baseline_label": None, "variance": {}}
    assert stat_list.match_stat_list(con, 999) == {"ok": False, "error": "Game 999 not found."}
    assert stat_list.match_stat_list(con, "x; DROP TABLE games") == {"ok": False, "error": "Unknown match."}
    assert con.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 1
    con.close()


def test_group_labels():
    assert stat_list.group_label("positioning") == "Positioning" and stat_list.group_label("demo") == "Demolitions"
    assert stat_list.group_label("territorial_pressure") == "Territorial pressure"


def test_api_match_stats_reads_the_data_root_read_only(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    con = db.connect(root / brand.DB_NAME)
    gid = _seed(con, SAMPLE, n_subtr=3)
    con.close()
    api = app.Api(SimpleNamespace(), root / "reports", root / "config.yaml")
    got = api.match_stats(gid)
    assert got["ok"] is True and round(got["values"][OWNER]["boost.amount_stolen"], 4) == 100.0  # Kept
    assert "rush.count" not in got["values"][OWNER], "a parser stat with no site key stays off the page"
    assert api.match_stats("nope") == {"ok": False, "error": "Unknown match."}
    empty = app.Api(SimpleNamespace(), tmp_path / "none" / "reports", tmp_path / "none" / "config.yaml")
    assert empty.match_stats(gid) == {"ok": False, "error": "No matches yet."}


# --- the surfaces: drawn in test_match_view_slow.py (tools/ui_match_surfaces.mjs and test_new_surface_files_render_text_and_draw_no_chevron)



def test_match_view_has_no_leak_flag_and_no_ssl_medians(tmp_path):
    """No benchmark row carries a leak flag or an SSL median (the meter scale is the value, the stored benchmark and
    the bands). test_match_view_private.py proves the old medians module is never read."""
    con = db.connect(tmp_path / brand.DB_NAME)
    gid = _game(con, tmp_path / "gone.replay")
    page = matches.match_detail(con, gid, tmp_path / "reports")
    assert page["ok"] and page["benchmarks"], page.get("benchmarks")
    for row in page["benchmarks"]:
        assert not {k for k in row if "leak" in k or "ssl" in k or "median" in k}, row
    assert not re.search(r'"(?:leak|ssl_median)"', json.dumps(page)), "a leak or SSL median key in the payload"
    con.close()


def test_the_hero_day_has_no_time(tmp_path, monkeypatch):
    """The match page's result box shows the day played, never the time: the hero's `day` is the day in the
    user's Windows form ("Sun, Nov 15"; the year only when it is not this year). `date_parts` (day and time) left."""
    from datetime import datetime
    from backpost import win_format
    monkeypatch.setenv(win_format.SEAM, "12 mdy")
    win_format.refresh()
    try:
        con = db.connect(tmp_path / brand.DB_NAME)
        gid = _game(con, tmp_path / "gone.replay")  # played 2026-11-15 21:00
        hero = matches.match_detail(con, gid, tmp_path / "reports")["hero"]
        con.close()
    finally:
        monkeypatch.undo()
        win_format.refresh()
    year = "" if datetime.now().year == 2026 else ", 2026"
    assert hero["day"] == f"Sun, Nov 15{year}" and "date_parts" not in hero, hero


def test_match_view_band_block_reads_band_baseline(tmp_path, monkeypatch):
    """The match view's "You against <band>" block reads the one band source of Home, Session and Progress
    (stat_list.band_baseline: the stat site's computed stats), with the same band choice (rank_benchmarks.current_band);
    the rank_benchmarks rows never reach it. Its rows carry no GC average and no judging field (gc_avg, gap, neutral)
    and the payload no bench_note."""
    from backpost import rank_benchmarks, report
    site = {"champion": {"core.score": 412.5, "core.saves": 1.25, "positioning.percent_behind_ball": 66.0,
                         "movement.avg_speed": 1600.0, "boost.bcpm": 401.0, "boost.bpm": 999.0,
                         "movement.percent_supersonic_speed": 12.0, "boost.amount_stolen": 300.0},
            "grand-champion": {"core.score": 455.0, "positioning.percent_behind_ball": 64.0,
                               "movement.avg_speed": 1650.0, "boost.bcpm": 430.0,
                               "movement.percent_supersonic_speed": 14.0}}
    path = tmp_path / "site_baseline.json"
    path.write_text(json.dumps({"built_at": "2026-11-17T08:50:26+00:00", "playlists": {"13": {
        band: {"n_replays": 200, "stats": {k: {"median": v, "p25": v - 1, "p75": v + 1, "n": 9} for k, v in vals.items()}}
        for band, vals in site.items()}}}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    con = db.connect(tmp_path / brand.DB_NAME)
    gid = _game(con, tmp_path / "gone.replay")
    # rank_benchmarks rows with other numbers: the old second source, which the block must not read
    con.executemany("INSERT INTO rank_benchmarks (playlist_id, rank_band, metric, median, n_players, n_replays, source, "
                    "computed_at) VALUES (13, ?, ?, ?, 9, 200, 'test', '2026-11-14')",
                    [(b, m, 1.0) for b in ("diamond", "champion") for m in ("score", "avg_speed", "bcpm", "bpm")])
    con.commit()

    def check(band):
        page = matches.match_detail(con, gid, tmp_path / "reports")
        base = stat_list.band_baseline(con, 13)
        assert base["band"] == band == rank_benchmarks.current_band(con, 13)
        rank = page["rank"]
        assert (rank["default"], rank["own"], rank["reference_label"]) == ([band], band, base["label"]), rank
        assert [b["band"] for b in rank["available"]] == ["champion", "grand-champion"], rank["available"]
        assert rank["updated_at"] == "2026-11-17T08:50:26+00:00"
        rows = {r["metric"]: r for r in page["benchmarks"]}
        # Only kept stats with a band median (score, speed, bcpm are cut; bpm is hidden)
        assert set(rows) == {"percent_supersonic_speed", "amount_stolen"}, sorted(rows)
        for metric, row in rows.items():
            key = stat_list.REPLAY_KEYS[metric]
            assert not {"gc_avg", "gap", "neutral"} & set(row), row
            if key in base["values"]:  # the same number as band_baseline gives Progress, Home and Session
                cell = row["bands"][band]
                assert cell["text"] == report.fmt(metric, base["values"][key], True), (metric, cell, base["values"])
                assert cell["gap_text"] == report.shown_gap(metric, row["value"], cell["text"]), cell
        assert "bench_note" not in page
        return rows

    rows = check("champion")  # no reading yet: the default band
    sonic = rows["percent_supersonic_speed"]["bands"]["champion"]["text"]
    assert sonic == report.fmt("percent_supersonic_speed", 12.0, True) != "1"
    assert set(rows["amount_stolen"]["bands"]) == {"champion"}  # one band holds boost stolen
    db.insert_mmr(con, 13, 1500, source="psynet")  # thresholds: Grand Champ
    con.commit()
    rows = check("grand-champion")
    assert rows["percent_supersonic_speed"]["bands"]["grand-champion"]["text"] == report.fmt(
        "percent_supersonic_speed", 14.0, True)
    # a playlist outside the file (casual): no band block, no rows
    con.execute("UPDATE games SET playlist_id = 6 WHERE id = ?", (gid,))
    con.commit()
    page = matches.match_detail(con, gid, tmp_path / "reports")
    assert page["rank"] is None and page["benchmarks"] == [] and stat_list.band_baseline(con, 6) is None
    con.close()


# --- a live-only match that later gets its replay. The Matches list (the data of the match pane,
# controller.ts liveToGame) holds one row per match: the live-only row while no replay is read, then the replay row
# with the same guid and no live row (no double row). The pane follows: tests/test_match_view_slow.py live_only_drawn. ---
def test_a_live_only_match_becomes_one_replay_row(tmp_path):
    from datetime import datetime, timezone
    con = db.connect(tmp_path / brand.DB_NAME)
    ended = datetime(2026, 11, 15, 21, 5).astimezone().astimezone(timezone.utc).isoformat(timespec="seconds")
    db.insert_match(con, GUID, ended, "3v3", 13, 3, 1, 1, "win", "x", None)
    con.commit()

    def rows():
        return [r for s in matches.match_list(con, tmp_path / "reports")["sessions"] for r in s["rows"]]
    before = rows()
    assert [(r["replay"], r["game_id"], r["match_guid"]) for r in before] == [(False, None, GUID)], before
    assert before[0]["result"] == "Win" and before[0]["score"] == "3-1"
    # the replay's guid in another form (dashes, lower case): the same match
    dashed = f"{GUID[:8]}-{GUID[8:12]}-{GUID[12:16]}-{GUID[16:20]}-{GUID[20:]}".lower()
    gid = _game(con, tmp_path / "a.replay", guid=None)
    db.link_match(con, dashed, gid, 13)
    con.commit()
    after = rows()
    assert [(r["replay"], r["game_id"]) for r in after] == [(True, gid)], after
    assert after[0]["match_guid"] == GUID
