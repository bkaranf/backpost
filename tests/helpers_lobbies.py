"""Shared builder for the tests of the "Your lobbies" choice: a database with the user's ranked matches and the kept
stats of every player in them, stored as the app stores a read replay, and the app over it. All players are made up."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backpost import app, db, matches, report, season_reset, site_stats, stat_list, stats_store

ME, SECOND = "Epic:Aa01", "Epic:bb02"  # the user's two accounts
SEASON_START = datetime(2026, 12, 14, 17, 0, tzinfo=timezone.utc)
SINCE = SEASON_START.astimezone().date()  # the pages show the local day: December 15 from UTC+7 on
NOW = datetime(2026, 12, 23, 22, 0, tzinfo=timezone.utc)


def stored(values: dict, seconds: float) -> list[tuple[str, str, float]]:
    """[(source, stored key, value)] of one player's shown stats: the parser's own counts of the whole match (boost in
    0 to 255, seconds of play) for the stats that the app keeps in that form, the shown value for the others."""
    share = seconds / 300
    presses = values.get("movement.count_powerslide", 1.0) * share
    parser = {"boost.count_stolen_small": ("boost.small_pads_stolen", share),
              "boost.amount_stolen": ("boost.amount_stolen", share * 255 / 100),
              "movement.count_powerslide": ("powerslide.press_count", share),
              "movement.avg_powerslide_duration": ("powerslide.total_duration", presses),
              "boost.percent_boost_0_25": ("boost.time_boost_0_25", seconds / 100),
              "boost.percent_boost_50_75": ("boost.time_boost_50_75", seconds / 100)}
    return [("subtr", parser[key][0], float(value) * parser[key][1]) if key in parser
            else (site_stats.SOURCE, key, float(value)) for key, value in values.items()]


class Lobbies:
    """The user's matches, oldest first: each `match` is ten minutes after the one before it."""

    def __init__(self, path, first: datetime = SEASON_START + timedelta(hours=1)):
        self.con = db.connect(path)
        self.when = first
        self.count = 0

    def match(self, others: dict, *, mine=95.0, me: str = ME, playlist: int = 11, when: datetime | None = None,
              seconds: float = 300.0) -> int:
        """One match of `me` with `others`, each player at one value for all kept stats or at {stat key: value}.
        `seconds`: the time played. Returns its game id."""
        when = when or self.when
        self.when = when + timedelta(minutes=10)
        self.count += 1
        guid = f"{self.count:08X}-ABCD-ABCD-ABCD-{self.count:012X}"
        stamp = when.astimezone(timezone.utc).strftime("%Y-%m-%d %H-%M-%S")
        gid = db.insert_game(self.con, dict(
            path=f"{guid}.replay", player_id=me, played_at=stamp, playlist_id=playlist,
            team_size={10: 1, 11: 2, 13: 3}.get(playlist, 2), duration_s=seconds, won=1, own_score=3, opp_score=1,
            active_seconds=seconds, match_guid=guid, game_key=f"guid:{guid}|{me}"))
        rows = {site_stats.SOURCE: [{"player": stats_store.MATCH_PLAYER, "key": stat_list.PLAY, "value": seconds}]}
        for player, values in {me: mine, **others}.items():
            shown = values if isinstance(values, dict) else dict.fromkeys(stat_list.KEPT, values)
            for source, key, value in stored(shown, seconds):
                rows.setdefault(source, []).append(
                    {"player": player, "key": key, "value": value, "is_owner": player == me, "team": int(player != me),
                     "name": f"Player {player[-4:]}"})
        for source, found in rows.items():
            stats_store.write_stats(self.con, stats_store.match_key_for_game(self.con, gid), found, source, "v1",
                                    played_at=stamp)
        self.con.commit()
        return gid

    def matches(self, n: int, values=(10.0, 14.0), **kwargs) -> list[int]:
        """`n` matches, each with players that are in no other match, one for each of `values`."""
        return [self.match({f"Epic:p{self.count + 1:04d}{i}": v for i, v in enumerate(values)}, **kwargs)
                for _ in range(n)]

    def session(self, matches: int) -> int:
        """One session of the newest `matches` matches. Returns its id."""
        run = self.con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')", (
            (self.when - timedelta(minutes=10 * matches)).isoformat(), self.when.isoformat())).lastrowid
        self.con.commit()
        return run


def tabs(con, gid: int, band) -> dict:
    """The Positioning and Speed tabs of one match against `band`, for a split of 50% slow, 25% fast and 25%
    supersonic: the made-up replays have no frames to read it from."""
    game = matches._rows(con, "SELECT * FROM games WHERE id = ?", (gid,))[0]
    ref = report._own_ref(con, SimpleNamespace(player_ids=[ME, SECOND]), 11, band=band, player_id=ME)
    return report.tab_model(con, game, [], [], [], {"slow": 50.0, "boost": 25.0, "supersonic": 25.0}, {}, ref)


@contextmanager
def app_over(folder):
    """The app over 49 ranked 2v2 matches of season 25, the user in Champion I. Each match has opponents at 10 and 60
    and a mate at 20: a median of 20 for the match page and an average of 30 for Session and Progress. The user is at
    15, then at 25 from the 41st match on. `fiftieth` plays the 50th, `match` one more
    (Lobbies.match) and `session` makes a session of the newest ones (Lobbies.session). The pages read the PC's clock,
    so season 25 stays the newest when the calendar gets the next."""
    cfg = folder / "config.yaml"
    cfg.write_text(f"player_ids: ['{ME}', '{SECOND}']\n", encoding="utf-8")
    reports = folder / "data" / "reports"
    (reports / "debrief").mkdir(parents=True)
    api = app.Api(SimpleNamespace(), reports, cfg)
    world = Lobbies(api._db_path())
    values = (10.0, 20.0, 60.0)
    ids = world.matches(40, values=values, mine=15.0) + world.matches(9, values=values, mine=25.0)
    db.insert_mmr(world.con, 11, 1075, "psynet", account_id=ME, tier=16, division=1)
    world.con.commit()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(season_reset, "season_starts",
                      lambda *_args, **_kwargs: [{"season": 25, "start": SEASON_START, "source": "calendar"}])
        yield SimpleNamespace(api=api, con=world.con, ids=ids, match=world.match, session=world.session,
                              fiftieth=lambda: ids.extend(world.matches(1, values=values, mine=25.0)))
    world.con.close()
