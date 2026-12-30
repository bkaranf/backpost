"""The match page compares a match with the rank its account had as the match started, from Rocket League's own record of
that match (owner ruling 2026-12-24). The newest reading is of a later day: after a promotion or a drop it names a rank
the player did not have in that match."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backpost import app, db, psynet, rank_benchmarks, site_stats, stat_list, stat_views, stats_store
from backpost.metrics import METRICS

FIRST, SECOND = "Epic:aa01", "Epic:BB02"  # made-up ids; the second in capitals, as an id matches in any case
DIAMOND_3, CHAMPION_1, PLATINUM_1 = 15, 16, 10  # PsyNet tiers
MEDIAN = {"platinum": 20.0, "platinum-1": 21.0, "diamond": 30.0, "diamond-3": 33.0, "champion": 40.0,
          "champion-1": 41.0}
SUPERSONIC = "movement.percent_supersonic_speed"
START = datetime(2026, 12, 10, 18, 0, tzinfo=timezone.utc)
AT_KICKOFF = {"band": "diamond-3", "label": "Diamond III", "before": 1004, "after": 1013, "change": 9}


def mu(mmr):
    return (mmr - 100) / 20


class World:
    def __init__(self, folder):
        cfg = folder / "config.yaml"
        cfg.write_text(f"player_ids: ['{FIRST}', '{SECOND}']\n", encoding="utf-8")
        self.reports = folder / "data" / "reports"
        (self.reports / "debrief").mkdir(parents=True)
        self.api = app.Api(SimpleNamespace(), self.reports, cfg)
        self.con = db.connect(self.api._db_path())
        self.count = 0

    def reading(self, account, mmr, tier, playlist=11):
        db.insert_mmr(self.con, playlist, mmr, "psynet", account_id=account, tier=tier, division=1)
        self.con.commit()

    def match(self, *accounts, playlist=11, guid=True):
        """One match with a replay from the side of each of `accounts`: its GUID, then each account's game id."""
        self.count += 1
        name = f"{self.count:08X}-ABCD-ABCD-ABCD-{self.count:012X}"
        stamp = (START + timedelta(minutes=10 * self.count)).strftime("%Y-%m-%d %H-%M-%S")
        ids = []
        for account in accounts:
            gid = db.insert_game(self.con, {
                **{m: 1.0 for m in METRICS}, "score": 300.0, "path": f"{name}{account[5:]}.replay",
                "player_id": account, "played_at": stamp, "playlist_id": playlist,
                "team_size": 1 if playlist == 10 else 2,
                "duration_s": 300.0, "active_seconds": 300.0, "won": 1, "own_score": 3, "opp_score": 1,
                "match_guid": name if guid else None, "game_key": f"guid:{name}|{account}"})
            rows = [{"player": account, "key": k, "value": 28.0, "is_owner": True, "team": 0, "name": "Owner"}
                    for k in stat_list.KEPT]
            rows.append({"player": stats_store.MATCH_PLAYER, "key": stat_list.PLAY, "value": 300.0})
            stats_store.write_stats(self.con, stats_store.match_key_for_game(self.con, gid), rows, site_stats.SOURCE,
                                    "v1", played_at=stamp)
            ids.append(gid)
        self.con.commit()
        return name, *ids

    def record(self, guid, account=FIRST, playlist=11, **over):
        """Stores the match history of `account` as the app does after Rocket League closes: one match, won, from
        Diamond III 1,004 to 1,013 MMR. `over`: fields of the match (bNoContest), the player (bAbandoned) or the
        skills (bValid, PrevTier, ...); a field set to None is left out."""
        skills = {"Mu": mu(1013), "PrevMu": mu(1004), "Sigma": 3.0, "PrevSigma": 3.0, "Tier": DIAMOND_3,
                  "PrevTier": DIAMOND_3, "Division": 2, "PrevDivision": 1, "bValid": True}
        player = {"PlayerID": f"Epic|{account[5:].upper()}|0", "LastTeam": 0, "bAbandoned": False}
        match = {"MatchGUID": guid, "Playlist": playlist, "RecordStartTimestamp": START.timestamp(),
                 "SecondsPlayed": 300,
                 "WinningTeam": 0, "bNoContest": False, "bForfeit": False}
        for name, value in over.items():
            place = skills if name in (*skills, "bValid") else player if name in player else match
            assert name in place, name
            place[name] = value
        player["Skills"] = {k: v for k, v in skills.items() if v is not None}
        match["Players"] = [player]
        assert psynet.store_history(self.con, [{"guid": guid, "match": match}], account) == 1


def compared(world, gid, band=None):
    """What one open match compares with: the page's answer (Overview, Positioning and speed) and All stats."""
    page, stats = world.api.match(gid, band), world.api.match_stats(gid, band)
    assert page["ok"] and stats["ok"], (page, stats)
    row = next(r for r in page["table"]["rows"] if r["key"] == SUPERSONIC)
    return SimpleNamespace(page=page, line=page.get("kickoff"), own=page["rank"]["own"], used=page["rank"]["used"],
                           names=(page["rank"]["own_label"], page["table"]["own_label"]),
                           medians={row["band_median"], *stats["baseline"].values()},
                           marked=[item["band"] for item in page["rank"]["picker"] if item["own"]])


@pytest.fixture
def world(tmp_path, monkeypatch):
    def cells(level, spread):
        return {key: {"median": level, "p25": level - spread, "p75": level + spread, "n": 2000}
                for key in (*stat_list.KEPT, *stat_list.REPLAY_KEYS.values())}
    baseline = tmp_path / "baseline.json"
    bands = {band: {"n_replays": 900, "stats": cells(level, 4.0), "mean10": cells(level, 2.0)}
             for band, level in MEDIAN.items()}
    baseline.write_text(json.dumps({"built_at": "2026-12-01T00:00:00+00:00", "playlists": {
        "10": {b: c for b, c in bands.items() if rank_benchmarks.base_band(b) == b}, "11": bands}}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", baseline)
    monkeypatch.setattr(rank_benchmarks, "_signed_in_player_id", lambda: FIRST)
    caches = (stat_list._BASELINE_CACHE, stat_list._BETTER_CACHE, stat_views._CACHE)
    for cache in caches:
        cache.clear()
    made = World(tmp_path)
    yield made
    made.con.close()
    for cache in caches:
        cache.clear()


def test_a_match_before_a_promotion_compares_with_the_rank_of_that_day(world):
    guid, gid = world.match(FIRST)
    world.record(guid)
    world.reading(FIRST, 1090, CHAMPION_1)
    got = compared(world, gid)
    assert got.line == AT_KICKOFF
    assert (got.own, got.used, got.marked) == ("diamond-3", "diamond-3", ["diamond"])
    assert got.names == ("Diamond III", "Diamond III") and got.medians == {MEDIAN["diamond-3"]}


def test_the_match_that_brought_the_promotion_counts_for_the_rank_before_it(world):
    guid, gid = world.match(FIRST)
    world.record(guid, Tier=CHAMPION_1, Mu=mu(1060), PrevMu=mu(1051))
    got = compared(world, gid)
    assert got.line == {**AT_KICKOFF, "before": 1051, "after": 1060}
    assert got.own == "diamond-3" and got.page["table"]["rank_known"] is True, "known with no reading at all"


def test_a_rank_the_player_picks_still_wins(world):
    guid, gid = world.match(FIRST)
    world.record(guid)
    for pick in ("platinum", "diamond", "champion-1"):
        got = compared(world, gid, pick)
        assert (got.used, got.medians) == (pick, {MEDIAN[pick]})
        assert (got.own, got.names, got.line) == ("diamond-3", ("Diamond III", "Diamond III"), AT_KICKOFF)


def test_1v1_compares_with_the_whole_rank_and_names_its_division(world):
    guid, gid = world.match(FIRST, playlist=10)
    world.record(guid, playlist=10)
    got = compared(world, gid)
    assert got.line == {**AT_KICKOFF, "band": "diamond"} and got.used == "diamond"


@pytest.mark.parametrize("recorded, other", [(FIRST, SECOND), (SECOND, FIRST)])
def test_two_accounts_in_one_match_never_share_a_record(world, recorded, other):
    """Rocket League's record of the match is kept for one account. The other one compares with its own reading."""
    world.reading(FIRST, 1090, CHAMPION_1)
    world.reading(SECOND, 1090, CHAMPION_1)
    world.reading(other, 750, PLATINUM_1)
    guid, *ids = world.match(FIRST, SECOND)
    world.record(guid, recorded)
    page = dict(zip((FIRST, SECOND), ids))
    mine, theirs = compared(world, page[recorded]), compared(world, page[other])
    assert (mine.line, mine.used, mine.medians) == (AT_KICKOFF, "diamond-3", {MEDIAN["diamond-3"]})
    assert (theirs.line, theirs.used, theirs.medians) == (None, "platinum-1", {MEDIAN["platinum-1"]})
    assert theirs.names == ("Platinum I", "Platinum I")


NOT_VALID = {
    "the skills are not valid": {"bValid": False},
    "the record does not say if they are": {"bValid": None},
    "no contest": {"bNoContest": True},
    "abandoned": {"bAbandoned": True},
    "no rank yet, in placements": {"PrevTier": 0},
    "no MMR before": {"PrevMu": None},
    "no MMR after": {"Mu": None},
    "another playlist": {"Playlist": 13},
}


@pytest.mark.parametrize("fault", NOT_VALID.values(), ids=NOT_VALID)
def test_a_record_that_is_not_valid_leaves_the_page_as_it_was(world, fault):
    guid, gid = world.match(FIRST)
    world.reading(FIRST, 1090, CHAMPION_1)
    before = world.api.match(gid), world.api.match_stats(gid)
    assert before[0].get("kickoff") is None and before[0]["rank"]["own"] == "champion-1"
    world.record(guid, **fault)
    assert (world.api.match(gid), world.api.match_stats(gid)) == before


def test_a_match_without_a_record_never_takes_the_one_that_started_with_it(world):
    world.reading(FIRST, 1090, CHAMPION_1)
    recorded, _ = world.match(FIRST)
    world.record(recorded)  # every record of this file has one start time
    _, unread = world.match(FIRST)
    _, nameless = world.match(FIRST, guid=False)
    for gid in (unread, nameless):
        got = compared(world, gid)
        assert (got.line, got.own, got.medians) == (None, "champion-1", {MEDIAN["champion-1"]})


def test_home_matches_and_session_compare_each_match_with_its_rank_at_kickoff(world):
    """After a promotion, Home, Matches and Session compare each match with its rank at kickoff (as the match page
    does), while session-level rank labels and Progress keep the newest reading."""
    world.reading(FIRST, 1090, CHAMPION_1)
    guid, gid = world.match(FIRST)
    unread, ended = "0" * 31 + "F", START + timedelta(minutes=25)
    db.insert_match(world.con, unread, ended.isoformat(), "2v2", 11, 2, 1, 1, "win", "rules", FIRST)
    (world.reports / "debrief" / f"live-{unread}.json").write_text(json.dumps({
        "live": True, "meta": {"playlist_id": 11}, "line": {}, "result": {"owner_team": 0}, "live_metrics": [],
        "live_metrics_raw": {"percent_supersonic_speed": 30.0}, "goals_live": []}), encoding="utf-8")
    run = world.con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
                            (START.isoformat(), (START + timedelta(minutes=30)).isoformat())).lastrowid
    world.con.commit()
    # Before kickoff records arrive, caches hold Champion I (newest reading)
    assert world.api.latest_report()["latest"]["live_metrics"][0]["ref_label"] == "Champion I"
    assert world.api.live_match(unread)["row"]["live_metrics"][0]["ref_label"] == "Champion I"
    assert world.api.session(run)["cards"][0]["highlights"][0]["band_label"] == "Champion I"
    # Store kickoff records (Diamond III) and verify Home, Matches, Session, live_match, report and Match view agree
    world.record(guid)
    world.record(unread)
    assert compared(world, gid).own == "diamond-3"
    assert world.api.live_match(unread)["row"]["live_metrics"][0]["ref_label"] == "Diamond III"
    from backpost import debrief
    assert debrief.build(world.con, gid, frames=False)["highlights"][0]["band_label"] == "Diamond III"
    live, played = world.api.matches()["sessions"][0]["rows"]
    assert (live["game_id"], live["live_metrics"][0]["ref_label"], played["band_label"]) == (
        None, "Diamond III", "Diamond III")
    assert played["highlight"]["band_label"] == "Diamond III"
    night = world.api.session(run)
    # Per-match rows on Session use kickoff rank; session-level own_label and usual keep the newest rank
    replay_card = next(c for c in night["cards"] if c["game_id"] == gid)
    live_card = next(c for c in night["cards"] if c["game_id"] is None)
    assert replay_card["highlights"][0]["band_label"] == "Diamond III"
    assert live_card["live_metrics"][0]["ref_label"] == "Diamond III"
    assert (night["own_label"], night["usual"]["own_band"]) == ("Champion I", "champion-1")
    # Home latest card: live-only latest_report invalidated to Diamond III, and replay card agrees across all fields
    assert world.api.latest_report()["latest"]["live_metrics"][0]["ref_label"] == "Diamond III"
    latest = world.api._latest_card(gid)
    assert latest["band_label"] == "Diamond III"
    assert latest["insights"]["ref_label"] == "Diamond III"
    assert latest["insights"]["highlights"][0]["band_label"] == "Diamond III"
    assert latest["stats"][0]["ref_label"] == "Diamond III"
    # Replay latest_report cache also invalidates when psynet_matches arrives for the newest replay match
    world.match(FIRST)  # advances the fixture clock to START + 20 min
    guid2, gid2 = world.match(FIRST)  # START + 30 min, newer than unread (START + 25 min)
    assert world.api.latest_report()["latest"]["band_label"] == "Champion I"
    world.record(guid2)
    assert world.api.latest_report()["latest"]["band_label"] == "Diamond III"
    # Progress stays on the newest rank
    assert world.api.progress("2v2")["own_band"] == "champion-1"


def test_a_database_from_before_the_records_opens_its_matches(world):
    _, gid = world.match(FIRST)
    world.reading(FIRST, 1090, CHAMPION_1)
    world.con.execute("DROP TABLE psynet_matches")
    world.con.commit()
    got = compared(world, gid)
    assert (got.line, got.own) == (None, "champion-1")


def test_your_lobbies_with_too_few_matches_keep_the_rank_at_kickoff(world):
    """Owner-approved plan of "Your lobbies", 2026-12-24: the choice is off under 50 matches of the season, and the
    page then keeps its default. A pick of "Your lobbies" stays held from a match of another mode."""
    guid, gid = world.match(FIRST)
    world.record(guid)
    world.reading(FIRST, 1090, CHAMPION_1)
    got = compared(world, gid, "lobbies")
    assert got.page["rank"]["lobbies"]["numbers"] is False
    assert got.used == "diamond-3" and got.medians == {MEDIAN["diamond-3"]}
