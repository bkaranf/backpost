"""Two Epic accounts of different rank on one PC: every surface compares a match with the rank of the account that
played it. One account is signed in and the other one holds the newest rank reading, so an answer that asks for the rank
and names no account is wrong for one of the two."""
import json
import queue
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backpost import app, db, debrief, live, rank_benchmarks, site_stats, stat_list, stat_views, stats_store
from backpost.metrics import METRICS

LOW, HIGH = "Epic:aa01", "Epic:bb02"  # made-up ids
READING = {LOW: (750, 10), HIGH: (1450, 19)}
KEY = {LOW: "platinum-1", HIGH: "grand-champion-1"}
RANK = {LOW: "Platinum I", HIGH: "Grand Champion I"}
LEVEL = {"platinum": 20.0, "platinum-1": 21.0, "champion": 40.0, "grand-champion": 60.0, "grand-champion-1": 61.0,
         "ssl": 80.0}
SUPERSONIC = "movement.percent_supersonic_speed"
FIRST_NIGHT = datetime(2026, 12, 10, 18, 0, tzinfo=timezone.utc)
# The ranks to pick from, and the target rank: they name other ranks by design
PICKS = {"available", "bands", "picker", "target"}


def ranks_in(answer) -> set[str]:
    """The name of each rank under SSL that `answer` holds anywhere, by its key or in a text."""
    if isinstance(answer, dict):
        return set().union(*(ranks_in(v) for k, v in answer.items() if k not in PICKS))
    if isinstance(answer, (list, tuple)):
        return set().union(*map(ranks_in, answer))
    if not isinstance(answer, str) or answer == "ssl":
        return set()
    if answer in LEVEL:
        return {rank_benchmarks.band_label(answer)}
    return set(re.findall(r"(?:Platinum|Grand Champion|(?<!Grand )Champion)(?: I+\b)?", answer))


class World:
    """A database with sessions of both accounts, and the app's page answers over it."""

    def __init__(self, folder):
        self.reports = folder / "data" / "reports"
        (self.reports / "debrief").mkdir(parents=True)
        cfg = folder / "config.yaml"
        cfg.write_text(f"player_ids: ['{LOW}', '{HIGH}']\n", encoding="utf-8")
        self.api = app.Api(SimpleNamespace(), self.reports, cfg)
        self.con = db.connect(self.api._db_path())
        self.nights = 0

    def read_rank(self, account):
        value, tier = READING[account]
        db.insert_mmr(self.con, 11, value, "psynet", account_id=account, tier=tier, division=1)
        self.con.commit()

    def session(self, account, games=2, live_only=1):
        """One session, a day after the last one: `games` 2v2 matches with a replay, then `live_only` without one."""
        self.nights += 1
        start = FIRST_NIGHT + timedelta(days=self.nights)
        made = [self.game(account, start + timedelta(minutes=10 * n)) for n in range(games)]
        for n in range(games, games + live_only):
            self.live_match(account, start + timedelta(minutes=10 * n + 6))
        end = start + timedelta(minutes=10 * (games + live_only))
        run = self.con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
                               (start.isoformat(), end.isoformat())).lastrowid
        self.con.commit()
        return SimpleNamespace(account=account, games=made, id=run, end=end)

    def game(self, account, when):
        guid, stamp = f"{int(when.timestamp()):032X}", when.strftime("%Y-%m-%d %H-%M-%S")
        gid = db.insert_game(self.con, {
            **{m: 1.0 for m in METRICS}, "percent_supersonic_speed": 30.0, "score": 300.0, "path": f"{guid}.replay",
            "player_id": account, "played_at": stamp, "playlist_id": 11, "team_size": 2, "duration_s": 300.0,
            "active_seconds": 300.0, "won": 1, "own_score": 3, "opp_score": 1, "match_guid": guid,
            "game_key": f"guid:{guid}|{account}"})
        rows = [{"player": account, "key": k, "value": 28.0 + gid % 2 * 4, "is_owner": True, "team": 0, "name": "Owner"}
                for k in stat_list.KEPT]
        rows.append({"player": stats_store.MATCH_PLAYER, "key": stat_list.PLAY, "value": 300.0})
        stats_store.write_stats(self.con, stats_store.match_key_for_game(self.con, gid), rows, site_stats.SOURCE, "v1",
                                played_at=stamp)
        return gid

    def live_match(self, account, ended):
        guid = f"{int(ended.timestamp()):031X}F"
        db.insert_match(self.con, guid, ended.isoformat(), "2v2", 11, 2, 1, 1, "win", "rules", account)
        (self.reports / "debrief" / f"live-{guid}.json").write_text(json.dumps({
            "live": True, "meta": {"playlist_id": 11}, "line": {}, "result": {"owner_team": 0}, "live_metrics": [],
            "live_metrics_raw": {"percent_supersonic_speed": 30.0, "avg_speed": 1500.0}, "goals_live": []}),
            encoding="utf-8")


@pytest.fixture
def world(tmp_path, monkeypatch):
    def cells(level, spread):
        return {key: {"median": level, "p25": level - spread, "p75": level + spread, "n": 2000}
                for key in (*stat_list.KEPT, *stat_list.REPLAY_KEYS.values())}
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps({"built_at": "2026-12-01T00:00:00+00:00", "playlists": {"11": {
        band: {"n_replays": 900, "stats": cells(level, 4.0), "mean10": cells(level, 2.0)}
        for band, level in LEVEL.items()}}}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", baseline)
    monkeypatch.setattr(rank_benchmarks, "_signed_in_player_id", lambda: LOW)
    caches = (stat_list._BASELINE_CACHE, stat_list._BETTER_CACHE, stat_views._CACHE)
    for cache in caches:
        cache.clear()
    made = World(tmp_path)
    yield made
    made.con.close()
    for cache in caches:
        cache.clear()


@pytest.mark.parametrize("signed_in", [LOW, HIGH])
def test_every_page_names_the_rank_of_the_account_that_played(world, monkeypatch, signed_in):
    """A match of the second account was compared with the rank of the signed-in one, or with the newest reading."""
    monkeypatch.setattr(rank_benchmarks, "_signed_in_player_id", lambda: signed_in)
    world.read_rank(LOW)
    world.read_rank(HIGH)
    for who in (LOW, HIGH):
        world.session(who, games=10, live_only=0)
    for run in [world.session(who) for who in (LOW, HIGH)]:
        who, gid = run.account, run.games[0]
        rank, median = RANK[who], LEVEL[KEY[who]]
        page, stats, night = world.api.match(gid), world.api.match_stats(gid), world.api.session(run.id)
        card, report = world.api._latest_card(gid), debrief.build(world.con, gid, frames=False)
        named = {"match page": page, "All stats": stats, "session": night, "Home's latest card": card, "report": report}
        assert {name: ranks_in(answer) for name, answer in named.items()} == dict.fromkeys(named, {rank})
        assert (page["rank"]["own"], page["rank"]["own_label"], page["table"]["own_label"]) == (KEY[who], rank, rank)
        assert next(row["band_median"] for row in page["table"]["rows"] if row["key"] == SUPERSONIC) == median
        assert set(stats["baseline"].values()) == {median}
        assert (card["rank_known"], card["band_label"]) == (True, rank)
        # The Session page and Home's Last session card read one answer: its tiles, its marks and its column agree
        usual = night["usual"]
        assert (usual["state"], usual["own_band"], usual["band"]["own_label"]) == ("ready", KEY[who], rank)
        assert next(row["band_value"] for row in usual["rows"] if row["key"] == SUPERSONIC) == median
        assert set(night["stats"]["baseline"].values()) == {median}
        assert [c["live_metrics"][0]["ref_label"] for c in night["cards"] if not c["replay"]] == [rank]
    # The Matches list goes from one account to the other and back, and each row keeps its own rank
    listed = world.api.matches()["sessions"]
    assert [ranks_in(session["rows"]) for session in listed] == [{RANK[who]} for who in (HIGH, LOW, HIGH, LOW)]
    live_rows = [row for session in listed for row in session["rows"] if row.get("live_metrics")]
    assert [row["live_metrics"][0]["ref_label"] for row in live_rows] == [RANK[HIGH], RANK[LOW]]
    # The Session page opens a match without a replay by its id, and the page reads that match alone
    alone = [world.api.live_match(row["match_guid"])["row"] for row in live_rows]
    assert [row["live_metrics"][0]["ref_label"] for row in alone] == [RANK[HIGH], RANK[LOW]]


def test_home_follows_the_last_match_from_one_account_to_the_other(world):
    world.read_rank(LOW)
    world.read_rank(HIGH)
    for who, live_only in ((HIGH, 0), (LOW, 0), (HIGH, 1), (LOW, 1)):
        world.session(who, games=1, live_only=live_only)
        latest = world.api.latest_report()["latest"]
        assert bool(live_only) == (latest.get("game_id") is None)
        assert ranks_in(latest) == {RANK[who]}


def test_a_session_with_both_accounts_keeps_each_match_with_its_own(world):
    """The parts that speak for the whole session take the account that played most of it."""
    world.read_rank(HIGH)
    world.read_rank(LOW)
    run = world.session(HIGH, games=2, live_only=0)
    world.game(LOW, run.end)
    world.con.execute("UPDATE rl_sessions SET ended_at = ?", ((run.end + timedelta(minutes=10)).isoformat(),))
    world.con.commit()
    night = world.api.session(run.id)
    assert [ranks_in(card) for card in night["cards"]] == [{RANK[HIGH]}, {RANK[HIGH]}, {RANK[LOW]}]
    assert [ranks_in(row) for row in world.api.matches()["sessions"][0]["rows"]] == [
        {RANK[LOW]}, {RANK[HIGH]}, {RANK[HIGH]}]
    assert ranks_in(night["stats"]) == {RANK[HIGH]}
    assert (night["own_label"], night["usual"]["own_band"]) == (RANK[HIGH], KEY[HIGH])


def test_a_session_says_when_its_account_is_not_the_one_on_progress(world):
    """"Your lobbies" on Progress belong to one account, so the Session page needs to know whose own rank was clicked
    (approved repair of a reported fault). Progress shows the ticked account with the most matches."""
    world.read_rank(HIGH)
    world.read_rank(LOW)
    runs = [world.session(LOW, games=1), world.session(HIGH, games=2)]

    def other_account():
        return [world.api.session(run.id)["usual"]["other_account"] for run in runs]
    assert other_account() == [True, False]
    world.api._config.write_text(f"player_ids: ['{LOW}']\n", encoding="utf-8")
    assert other_account() == [False, True]


def test_a_session_without_replays_belongs_to_the_account_that_played_it(world):
    run = world.session(HIGH, games=0, live_only=2)
    world.read_rank(HIGH)
    world.read_rank(LOW)
    world.con.execute("UPDATE mmr SET entered_at = ?", (run.end.isoformat(timespec="seconds"),))
    world.con.commit()
    night = world.api.session(run.id)
    assert [ranks_in(card) for card in night["cards"]] == [{RANK[HIGH]}] * 2
    assert [card["after"] for card in night["mmr"]] == [READING[HIGH][0]]


def test_the_session_marks_the_own_rank_before_its_comparison_is_ready(world):
    """The page reads the mark from the session's own answer, so an account with too few matches needs it too."""
    world.read_rank(HIGH)
    world.read_rank(LOW)
    run = world.session(HIGH)
    usual = world.api.session(run.id)["usual"]
    assert (usual["state"], usual["own_band"]) == ("thin", KEY[HIGH])
    ranks = usual["bands"]
    assert KEY[HIGH] in json.dumps(ranks)
    world.con.execute("DELETE FROM stat_values")
    world.con.commit()
    stat_views._CACHE.clear()
    usual = app.session_detail(world.con, run.id, world.reports, now=run.end + timedelta(seconds=5))["usual"]
    assert (usual["state"], usual["own_band"], usual["bands"]) == ("filling", KEY[HIGH], ranks)


def test_an_account_with_no_reading_never_shows_the_rank_of_the_other(world):
    """Its rank is not read yet, so its matches compare with Champion and claim no rank of their own."""
    world.read_rank(LOW)
    run = world.session(HIGH)
    gid = run.games[-1]
    page, night, latest = world.api.match(gid), world.api.session(run.id), world.api._latest_card(gid)
    for answer in (page, world.api.match_stats(gid), night, debrief.build(world.con, gid, frames=False)):
        assert ranks_in(answer) == {"Champion"}
    assert (page["rank"]["own"], page["rank"]["own_label"], page["rank"]["detected_at"]) == (None, None, None)
    assert (page["table"]["own_label"], page["table"]["rank_known"]) == (None, False)
    assert (latest["rank_known"], latest["band_label"]) == (False, rank_benchmarks.NO_RANK_LABEL)
    assert (night["own_label"], night["usual"]["own_band"]) == (None, None)
    assert [row.get("band_label") for row in world.api.matches()["sessions"][0]["rows"]] == [None] * 3


def test_the_rank_chip_names_no_rank_that_nobody_read(world):
    """A reading typed by hand names no account: the session keeps its MMR, and the chip names no rank for it. Once the
    rank of the account is read, the chip names the rank of that MMR, not the newest one."""
    world.read_rank(LOW)
    run = world.session(HIGH)
    typed = "INSERT INTO mmr (playlist, value, entered_at, source) VALUES (11, 1200, ?, 'manual')"
    world.con.execute(typed, (run.end.isoformat(timespec="seconds"),))
    world.con.commit()
    chip, = world.api.session(run.id)["mmr"]
    assert (chip["after"], chip["rank_label"], chip["band_label"], chip["band"]) == (1200, None, None, None)
    world.read_rank(HIGH)
    chip, = world.api.session(run.id)["mmr"]
    assert (chip["after"], chip["rank_label"], chip["band_label"]) == (1200, "Champion", "Champion")


def test_a_reading_that_names_no_account_counts_until_one_does(world):
    """An older database can hold readings without an account: the rank of every account while no reading names one."""
    own = rank_benchmarks.known_own_label
    db.insert_mmr(world.con, 11, 750, "psynet", tier=10, division=1)
    assert (own(world.con, 11, LOW), own(world.con, 11, HIGH)) == (RANK[LOW], RANK[LOW])
    world.read_rank(HIGH)
    assert (own(world.con, 11, LOW), own(world.con, 11, HIGH)) == (None, RANK[HIGH])
    assert own(world.con, 11, HIGH.replace("bb", "BB")) == RANK[HIGH], "one account, its id in another case"


def test_the_live_sheet_compares_with_the_account_in_the_match(world):
    world.read_rank(LOW)
    world.read_rank(HIGH)
    for n, who in enumerate((LOW, HIGH, LOW)):
        shown = SimpleNamespace(q=queue.Queue())
        client = live.LiveClient([LOW, HIGH], world.api._db_path(), overlay=shown)
        client.connected = True
        players = [{"PrimaryId": f"Epic|{who[5:]}|0", "Name": "Owner", "TeamNum": 0, "Score": 100},
                   {"PrimaryId": "Epic|cc03|0", "Name": "Other", "TeamNum": 1, "Score": 50}]
        game = {"PlaylistId": 11, "TimeSeconds": 200, "bOvertime": False, "Team0Score": 1, "Team1Score": 0}
        try:
            for now_s, name, data in ((1.0, "RoundStarted", {}),
                                      (2.0, "UpdateState", {"Game": game, "Players": players}),
                                      (3.0, "MatchEnded", {"WinnerTeamNum": 0})):
                client._handle({"Event": name, "Data": {"MatchGuid": f"{n + 1:032X}", **data}}, now_s)
            client._handle(None, 20.0)
        finally:
            if client._con is not None:
                client._con.close()
        ended = [data["band_ref"] for kind, data in shown.q.queue if kind == "ended"]
        assert [(ref["label"], set(ref["values"].values())) for ref in ended] == [
            (f"{RANK[who]} median", {LEVEL[KEY[who]]})]
