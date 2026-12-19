"""A Ranked 1v1 game (playlist 10) reaches every engine payload a surface reads, with the shipped band
file that holds the 1v1 cells (playlist "10"). Each payload is built with no error and no swallowed warning, compares
with the 1v1 band of the rank reading (Champion with no reading), and says no false word: no MVP, no assists, no
team-mates, no team chips."""
from __future__ import annotations

import json
import re
from datetime import datetime

import pytest

from backpost import (db, debrief, logutil, matches, progress, rank_benchmarks, stat_list, stat_views,
                      stats_store)
from test_stats_1v1 import ALL_SOLO_HIDDEN, OPP, OWNER, _write_full_1v1_game

NOW = datetime(2026, 11, 20, 20, 0, 0)
# Words a 1v1 payload must not hold: a teammate stat, assists, an MVP, a team chip, a place on score
FALSE_WORDS = re.compile(r"(?i)\bassists?\b|\bmvp\b|team-?mates?|\bmates\b|most back|most forward|"
                         r"last defender|blue team|orange team|of 2 on score")
RANK_STATES = ("no reading", "mmr only", "tier")


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))
    monkeypatch.setattr(rank_benchmarks, "_signed_in_player_id", lambda: None)  # no Epic sign-in read
    stat_views._CACHE.clear()
    stat_list._BASELINE_CACHE.clear()
    logutil.reset()
    warned: list[str] = []
    monkeypatch.setattr(logutil, "emit", warned.append)
    return warned


def _real_1v1_game(con, n):
    """A 1v1 game as the pipeline stores it: subtr gives core.assists (0) and the last-defender count, site_stats gives
    no role key and no mate distance (no team-mate: site_stats.py _stats, `if a["mates_t"] > 0`)."""
    gid, mk = _write_full_1v1_game(con, n)
    hidden = [k for k in ALL_SOLO_HIDDEN if k not in ("core.assists", "positioning.goals_against_while_last_defender")]
    con.execute(f"DELETE FROM stat_values WHERE match_key = ? AND stat_key IN ({','.join('?' * len(hidden))})",
                (mk, *hidden))
    con.commit()
    return gid


def _seed(tmp_path, state):
    con = db.connect(tmp_path / "backpost.db")
    gids = [_real_1v1_game(con, n) for n in range(1, 8)]  # 7 games: past the 5 of a usual
    if state == "mmr only":  # the --mmr 1v1 path: a value with no tier
        db.insert_mmr(con, 10, 905, source="manual")
    elif state == "tier":  # a PsyNet reading: Diamond II
        db.insert_mmr(con, 10, 905, source="psynet", account_id=OWNER, tier=14, division=1)
    con.commit()
    return con, gids


def _text(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def test_the_shipped_band_file_holds_every_1v1_cell():
    """The premise of this file: the release ships a 1v1 band for every rank, with no team-mate stat in it."""
    assert all(stat_list.band_cell(10, band) for band in rank_benchmarks.BAND_ORDER)
    cells = json.loads(stat_list.BASELINE_FILE.read_text(encoding="utf-8"))["playlists"]["10"]
    assert set(cells) == set(rank_benchmarks.BAND_ORDER)
    assert all("positioning.avg_distance_to_mates" not in c["stats"] for c in cells.values())


@pytest.mark.parametrize("state", RANK_STATES)
def test_a_1v1_rank_reading_picks_the_1v1_band_to_compare_with(tmp_path, state):
    con, _ = _seed(tmp_path, state)
    if state == "no reading":
        assert rank_benchmarks.current_rank(con, 10) is None
        assert rank_benchmarks.band_above(con, 10) is None
        assert progress.own_band(con, 10) is None  # no Champion fallback on Progress
    else:
        # 905 is Diamond on the 1v1 floors (rank_thresholds.json "10": diamond 800, champion 980); tier 14 is Diamond II
        assert rank_benchmarks.current_band(con, 10) == "diamond"
        assert rank_benchmarks.band_above(con, 10) == "champion"
        assert progress.own_band(con, 10) == "diamond"
        want = "Diamond II" if state == "tier" else "Diamond"
        assert rank_benchmarks.own_label(con, 10) == want
    # the 1v1 cell of the reading's band; with no reading, the Champion cell
    want = "champion" if state == "no reading" else "diamond"
    base = stat_list.band_baseline(con, 10)
    assert (base["band"], base["mode"]) == (want, "1v1"), base
    con.close()


@pytest.mark.parametrize("state", RANK_STATES)
def test_every_1v1_payload_builds_with_its_band_and_no_false_word(tmp_path, state, _env):
    warned = _env
    con, gids = _seed(tmp_path, state)
    band = "champion" if state == "no reading" else "diamond"  # the band of the reading; Champion with none
    gid = gids[0]  # the newest game: 6 earlier 1v1 games make its usual
    game = matches._rows(con, "SELECT * FROM games WHERE id = ?", (gid,))[0]
    assert game["playlist_id"] == 10

    # Match view
    page = matches.match_detail(con, gid, tmp_path / "reports")
    assert page["ok"], page
    assert page["hero"]["finish"] is None  # no MVP and no place on score in 1v1
    assert page["benchmarks"] and all(set(b["bands"]) == set(rank_benchmarks.BAND_ORDER) for b in page["benchmarks"])
    assert (page["rank"]["used"], page["rank"]["playlist_label"]) == (band, "1v1"), page["rank"]
    table = matches.stat_table(con, game)
    assert (table["band"], table["mode"]) == (band, "1v1")
    assert not FALSE_WORDS.search(_text(table)), _text(table)
    hero_board = {k: v for k, v in page.items() if k not in ("scoreboard",)}
    assert not re.search(r"(?i)team-?mates?|\bmates\b|most back|most forward|last defender|of 2 on score",
                         _text(hero_board))

    # Home: the last-game card and the highlights
    home = matches.home_insights(con, game)
    assert home["mode"] == "1v1"
    assert home["ref_kind"] == "band", home
    assert home.get("highlights")  # None means the highlights failed (logged)
    assert not FALSE_WORDS.search(_text(home)), _text(home)
    for h in home["highlights"]:
        assert h.get("band") == band, h

    # Matches list
    listing = matches.match_list(con, tmp_path / "reports")
    text = _text(listing)
    assert "Ranked 1v1" in text
    assert not re.search(r"(?i)\bmvp\b|team-?mates?|most back|last defender", text)

    # Progress, the playlist switch on 1v1, every range
    for range_ in ("week", "month", "all"):
        pg = progress.progress(con, "1v1", range_, now=NOW)
        assert pg["ok"] and pg["playlist"] == "1v1" and pg["compare"] == band, pg
        assert [b["key"] for b in pg["bands"]] == list(rank_benchmarks.BAND_ORDER)
        assert not FALSE_WORDS.search(_text(pg)), _text(pg)

    # Session: the usual of the session's games
    usual = stat_views.session_usual(con, gids[:3])
    assert not FALSE_WORDS.search(_text(usual)), _text(usual)

    # The sheet's report model (the fact line's place on score and the scoreboard MVP)
    model = debrief.game_model(con, gid, frames=False)
    assert not re.search(r"(?i)team-?mates?|\bmates\b|most back|most forward|last defender",
                         _text(model.get("rows") or [])), _text(model.get("rows"))

    assert not warned, warned  # nothing failed quietly
    con.close()


def stats_store_roster(con, gid):
    from backpost import match_store
    game = matches._rows(con, "SELECT * FROM games WHERE id = ?", (gid,))[0]
    players = match_store.roster_without_detail(con, game)
    assert {p.remote_id for p in players} == {OWNER, OPP}
    return players


def test_the_1v1_scoreboard_roster_keeps_its_counts_for_the_ui(tmp_path):
    """The stored roster keeps every count (assists included); the surface leaves the column out."""
    con, gids = _seed(tmp_path, "no reading")
    players = stats_store_roster(con, gids[0])
    owner = next(p for p in players if p.remote_id == OWNER)
    assert (owner.goals, owner.shots, owner.saves, owner.assists) == (3, 5, 2, 0)
    assert stats_store.match_key_for_game(con, gids[0])
    con.close()
