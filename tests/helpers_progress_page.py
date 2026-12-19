"""A multi-month history database for the Progress engine tests and the page fixtures.

`build(path)` writes a database with a known shape (seeded, no randomness left to the run):
- the owner ("Epic:me"): 2v2 games sparse in Aug to Dec 2024, then from 1 Jul 2026 to 12 Nov 2026 every few days;
  3v3 games on fewer days; no Rocket League run (rl_sessions) at all, so nothing here needs a live session;
- a second account ("Epic:alt"): 3 games that must stay out;
- one abandoned 2v2 game (ledger outcome 'abandoned', joined to its game) that counts nowhere;
- live-only 2v2 matches (ledger rows with no replay game): one win and one loss on 10 Nov 2026, and one ledger row
  whose MatchGuid matches a stored game (counted once);
- 2v2 MMR readings from 1 Sep 2026 (rising, tiers 16 to 17), one 3v3 reading;
- goals against on the analysed 2v2 games (low boost most, then double commit, kickoff goal; empty-net and
  untagged goals too);
- each game's five card stats also as stored stat rows (stat_values, source 'replay', the site's bare names
  under the game's game_key), the rows the Progress cards and the stat trend read;
- the other kept stats (stat_list.KEPT) as 'site_aligned' rows (the aligned keys and the match row's play time)
  and parser rows (source 'subtr'), drawn from a second seeded draw per game so the first draw's games stay the same.
NOW is the fixed clock the tests pass to progress.progress."""
from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone

NOW = datetime(2026, 11, 13, 12, 0, tzinfo=timezone.utc)
OWNER, ALT = "Epic:me", "Epic:alt"


def header(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%d %H-%M-%S")


def build(path) -> dict:
    """Write the database; returns {"games": {playlist_id: [(when, won, game_id)]}, "abandoned": id}."""
    from backpost import db, site_stats, stat_list, stats_store
    rnd = random.Random(44)
    con = db.connect(path)
    out = {"games": {11: [], 13: []}}
    n = 0

    def game(when, pid, won, player=OWNER, guid=None, base=0.0):
        nonlocal n
        n += 1
        stats = {"percent_supersonic_speed": round(9 + base * 4 + rnd.uniform(-2, 2), 2),
                 "avg_speed": round(1400 + base * 120 + rnd.uniform(-60, 60), 1),
                 "bcpm": round(370 + base * 50 + rnd.uniform(-30, 30), 1),
                 "amount_stolen": round(420 + rnd.uniform(-80, 80), 1),
                 "percent_behind_ball": round(68 + rnd.uniform(-4, 4), 2)}
        gid = db.insert_game(con, {
            "path": f"history-{n}.replay", "player_id": player, "played_at": header(when), "playlist_id": pid,
            "team_size": 2 if pid == 11 else 3, "won": int(won), "own_score": 3 if won else 1,
            "opp_score": 1 if won else 3, "match_guid": guid, "game_key": f"history-{n}", **stats})
        stats_store.write_stats(con, guid or f"history-{n}", [{"player": player, "key": k, "value": v, "is_owner": True}
                                                         for k, v in stats.items()], "replay", "history",
                                played_at=header(when))
        kept = random.Random(215_000 + n)  # the kept stats' own draw
        aligned = {"movement.percent_high_air": round(4 + base * 2 + kept.uniform(-1, 1), 2),
                   "movement.percent_low_air": round(18 + base * 2 + kept.uniform(-2, 2), 2),
                   "positioning.avg_distance_to_ball": round(2500 - base * 100 + kept.uniform(-150, 150), 1),
                   "positioning.avg_distance_to_ball_no_possession": round(2800 + kept.uniform(-200, 200), 1),
                   "positioning.avg_distance_to_mates": round(2300 + kept.uniform(-200, 200), 1),
                   "positioning.percent_neutral_third": round(37 + base * 2 + kept.uniform(-3, 3), 2)}
        parser = {"boost.time_boost_0_25": round(95 - base * 10 + kept.uniform(-10, 10), 1),
                  "boost.time_boost_50_75": round(45 + kept.uniform(-8, 8), 1),
                  "powerslide.total_duration": round(28 + kept.uniform(-4, 4), 2),
                  "powerslide.press_count": float(55 + round(base * 20) + kept.randint(-8, 8)),
                  "boost.small_pads_stolen": float(4 + kept.randint(0, 4))}
        match = guid or f"history-{n}"
        stats_store.write_stats(con, match, [{"player": player, "key": k, "value": v, "is_owner": True}
                                             for k, v in aligned.items()]
                                + [{"player": stats_store.MATCH_PLAYER, "key": stat_list.PLAY, "value": 300.0}],
                                site_stats.SOURCE, "history", played_at=header(when))
        stats_store.write_stats(con, match, [{"player": player, "key": k, "value": v, "is_owner": True}
                                             for k, v in parser.items()], "subtr", "history", played_at=header(when))
        if player == OWNER:
            out["games"][pid].append((when, bool(won), gid))
        return gid

    # 2024: a few sparse 2v2 games, one a month
    for month in (8, 9, 10, 11, 12):
        game(datetime(2024, month, 10, 20, 0, tzinfo=timezone.utc), 11, month % 2 == 0)
    # 2026: from 1 Jul, a session every 3 days of 3 to 6 games ten minutes apart; the skill rises with the date
    day = datetime(2026, 7, 1, 19, 0, tzinfo=timezone.utc)
    while day < datetime(2026, 11, 13, tzinfo=timezone.utc):
        base = (day - datetime(2026, 7, 1, tzinfo=timezone.utc)).days / 135
        for k in range(rnd.randint(3, 6)):
            when = day + timedelta(minutes=10 * k)
            gid = game(when, 11, rnd.random() < 0.45 + 0.15 * base, base=base)
            # no goal-against rows are stored (the goal analysis left); the draws that picked their tags stay,
            # so the seeded database keeps the same games
            for _ in range(rnd.randint(0, 3)):
                rnd.choice(range(7))
        if day.day % 2 == 0:
            for k in range(2):
                game(day + timedelta(hours=3, minutes=10 * k), 13, k == 0, base=base)
        day += timedelta(days=3)
    for k in range(3):
        game(datetime(2026, 10, 20 + k, 18, 0, tzinfo=timezone.utc), 11, True, player=ALT)
    # one abandoned 2v2 game: its ledger row is joined to the game
    gone = game(datetime(2026, 11, 11, 23, 0, tzinfo=timezone.utc), 11, False, guid="ABAN0000")
    out["games"][11] = [g for g in out["games"][11] if g[2] != gone]
    db.insert_match(con, "ABAN0000", "2026-11-11T23:06:00+00:00", "2v2", 11, 0, 0, 0, "abandoned", "rules", OWNER)
    # live-only ledger rows: a win and a loss with no replay; one more whose game is stored (counted once)
    db.insert_match(con, "LIVE0001", "2026-11-10T21:00:00+00:00", "2v2", 11, 3, 1, 1, "win", "rules", OWNER)
    db.insert_match(con, "LIVE0002", "2026-11-10T21:10:00+00:00", "2v2", 11, 0, 2, 0, "loss", "rules", None)
    twin = game(datetime(2026, 11, 12, 21, 0, tzinfo=timezone.utc), 11, True, guid="TWIN0001", base=1.0)
    con.execute("INSERT INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, outcome, "
                "game_id, coach_version, player_id) VALUES ('TWIN-0001', '2026-11-12T21:06:00+00:00', '2v2', 11, 3, "
                "1, 1, 'win', NULL, 'rules', ?)", (OWNER,))
    out["twin"] = twin
    out["abandoned"] = gone
    # MMR: 2v2 readings every 5 days from 1 Sep (1050 rising to 1190), one 3v3 reading
    value, when = 1050, datetime(2026, 9, 1, 22, 0, tzinfo=timezone.utc)
    while when < NOW:
        tier = 16 if value < 1100 else 17
        con.execute("INSERT INTO mmr (playlist, value, entered_at, source, account_id, tier) VALUES (11, ?, ?, "
                    "'psynet', ?, ?)", (value, when.isoformat(timespec="seconds"), OWNER, tier))
        value += 7
        when += timedelta(days=5)
    con.execute("INSERT INTO mmr (playlist, value, entered_at, source, account_id, tier) VALUES (11, 1500, ?, "
                "'psynet', ?, 19)", ("2026-11-01T22:00:00+00:00", ALT))  # the other account's reading stays out
    con.execute("INSERT INTO mmr (playlist, value, entered_at, source, account_id, tier) VALUES (13, 1120, ?, "
                "'psynet', ?, 17)", ("2026-11-12T22:00:00+00:00", OWNER))
    con.commit()
    out["mmr_last"] = value - 7
    con.close()
    return out


def fixtures(tmp_dir) -> dict:
    """The Progress page fixtures of ui/smoke/progress-setup.fixtures.json (keys pg_*): engine answers over build()'s database at
    NOW, plus the hand-made edge answers (empty, a range with no game, no rank, no replay, long numbers)."""
    import copy
    from pathlib import Path
    from backpost import db, progress
    path = Path(tmp_dir) / "history-fixtures.db"
    if path.exists():
        path.unlink()
    build(path)
    con = db.connect(path)
    out = {}
    for playlist in ("2v2", "3v3"):
        for range_ in progress.RANGES:
            out[f"pg{playlist[0]}_{range_}"] = progress.progress(con, playlist, range_, now=NOW)
    # the compare row's picks (the engine's answer for a picked band) and 1v1 (no game, then games and a reading)
    for band in ("bronze", "ssl"):
        out[f"pg2_90d_{band}"] = progress.progress(con, "2v2", "90d", now=NOW, band=band)
    picked_bronze_3v3 = progress.progress(con, "3v3", "90d", now=NOW, band="bronze")
    out["pg1_90d_empty"] = progress.progress(con, "1v1", "90d", now=NOW)
    for i in range(6):
        when = NOW - timedelta(days=6 - i, hours=3)
        db.insert_game(con, {"path": f"history-1v1-{i}.replay", "player_id": OWNER, "played_at": header(when),
                             "playlist_id": 10, "team_size": 1, "won": int(i % 3 != 0), "own_score": 2, "opp_score": 1,
                             "game_key": f"history-1v1-{i}"})
    con.execute("INSERT INTO mmr (playlist, value, entered_at, source, account_id) VALUES (10, 1000, ?, 'psynet', ?)",
                ((NOW - timedelta(days=1)).isoformat(timespec="seconds"), OWNER))
    con.commit()
    out["pg1_90d"] = progress.progress(con, "1v1", "90d", now=NOW)
    con.close()
    base = out["pg2_90d"]
    out["pg_empty"] = dict(progress.empty("2v2", "90d"), total_games=3, need=2)
    out["pg_empty_none"] = progress.empty("2v2", "90d")
    out["pg_none"] = dict(progress.empty("2v2", "30d"), empty=False, need=0, total_games=base["total_games"])
    no_rank = copy.deepcopy(base)
    no_rank["rank"] = {"value": None, "label": None, "readings": 0, "first": None, "delta": None, "series": [],
                       "season_start": None, "top": None}
    no_rank["own_band"] = None  # no reading: the engine compares with Champion, no "You" tag
    out["pg_no_rank"] = no_rank
    # a thin band (50 to 499 replays) picked and a band with no numbers (under 50), on the 3v3 page (simulated)
    thin = copy.deepcopy(picked_bronze_3v3)
    for row in thin["bands"]:
        if row["key"] == "bronze":
            row["replays"] = 62
        if row["key"] == "ssl":
            row.update(replays=31, numbers=False)
    out["pg_thin"] = thin
    no_replay = copy.deepcopy(out["pg2_last20"])
    no_replay.update(with_replay=0)
    out["pg_no_replay"] = no_replay
    flat = copy.deepcopy(base)
    flat["rank"]["delta"] = 0
    out["pg_flat"] = flat
    long = copy.deepcopy(out["pg2_all"])
    long.update(games=12345, total_games=12345, sessions=1234, with_replay=12000)
    long["rank"].update(value=2034, label="Supersonic Legend", delta=-1234,
                        top=progress.rank_top(11, 2034, 22, NOW))  # over the top floor: "Top < 0.054%"
    long["record"].update(wins=6789, losses=5556)
    out["pg_long"] = long
    return out


SAMPLE_RESULTS = "progress_sample_results.json"  # tests/fixtures: a made-up win and loss order per playlist
SAMPLE_TRENDS = "progress_sample_trends.json"    # tests/fixtures: a made-up 3v3 trend of every listed stat
SAMPLE_GAMES = {"2v2": 176, "3v3": 248}          # the made-up history: games per playlist, oldest first
SAMPLE_TREND_POINTS = 40
SAMPLE_BAND = "champion"                         # the shipped site band the made-up stat values are drawn around
SAMPLE_START = datetime(2026, 3, 2, 18, 0, tzinfo=timezone.utc)


def _sample_won(rng: random.Random, games: int) -> list[int]:
    """A streaky made-up order of wins (1) and losses (0): a result repeats the one before it 3 times in 5."""
    won = [rng.randrange(2)]
    while len(won) < games:
        won.append(won[-1] if rng.random() < 0.6 else 1 - won[-1])
    return won


def _sample_times(rng: random.Random, games: int) -> list[datetime]:
    """Made-up game times, oldest first: play days 1 to 4 days apart, 3 to 8 games a day, 6 to 9 minutes apart."""
    out, day = [], SAMPLE_START
    while len(out) < games:
        when = day + timedelta(minutes=rng.randrange(0, 180))
        for _ in range(rng.randint(3, 8)):
            out.append(when)
            when += timedelta(minutes=rng.randint(6, 9))
        day += timedelta(days=rng.randint(1, 4))
    return out[:games]


def sample_trend(key: str, won: list[int], times: list[datetime], rng: random.Random, base: dict | None,
                 gaps: int = 0) -> dict:
    """A made-up 3v3 90-day answer of one stat in progress.stat_trend's shape: one value a game drawn around the
    band's median (spread from its middle half), none on `gaps` games, the newest SAMPLE_TREND_POINTS points, rolling
    the mean of the last progress.ROLL values (over the games before the range too), the band's middle half as the
    drawn band."""
    from backpost import progress, rank_benchmarks as rb, stat_list
    info = stat_list._entry(key)
    base = base or {"values": {}, "lo": {}, "hi": {}}
    med = base["values"].get(key, 1.0)
    lo, hi = base["lo"].get(key, 0.75 * med), base["hi"].get(key, 1.25 * med)
    spread = max((hi - lo) / 1.35, abs(med) * 0.05, 1e-4)
    missing = set(rng.sample(range(len(won)), gaps))
    vals = []
    for i in range(len(won)):
        v = rng.gauss(med, spread)
        v = min(max(v, 0.0), 100.0) if info["unit"] == "%" else (max(v, 0.0) if med >= 0 else v)
        vals.append(None if i in missing else (float(round(v)) if info["unit"] == "" and info["precision"] == 0
                                               else round(v, 4)))
    since = times[-1] - timedelta(days=90)
    in_range = [i for i in range(len(won)) if times[i] >= since]
    known = [i for i in in_range if vals[i] is not None]
    ms = [int(t.timestamp() * 1000) for t in times]

    def roll(i):
        last = [v for v in vals[:i + 1] if v is not None][-progress.ROLL:]
        return round(sum(last) / len(last), 4)

    kept = known[-SAMPLE_TREND_POINTS:]
    label = rb.LABELS[SAMPLE_BAND]
    scale = info["scale"]
    return {"ok": True, "playlist": "3v3", "range": "90d", "key": key, "info": info,
            "games": len(in_range), "n": len(known), "total": sum(v is not None for v in vals),
            "points": [[ms[i], vals[i], bool(won[i])] for i in kept], "rolling": [[ms[i], roll(i)] for i in kept],
            "recent": round(sum(vals[i] for i in known[-progress.ROLL:]) / len(known[-progress.ROLL:]), 4),
            "mean": round(sum(vals[i] for i in known) / len(known), 4),
            "first": times[known[0]].date().isoformat(), "last": times[known[-1]].date().isoformat(),
            "bands": [{"label": f"{label} middle half", "rank": label, "lo": round(lo * scale, 4),
                       "hi": round(hi * scale, 4)}],
            "better": progress._better(13, key)}


def sample_fixtures(out_dir) -> list:
    """The two made-up fixtures of the Progress page tests, seeded, no player's data: the won flag of every game per
    playlist, oldest first (the shape of progress._rows' won), and for each listed stat a 3v3 90-day answer of
    progress.stat_trend (sample_trend) on the 3v3 order of the first. Usage: python tests/helpers_progress_page.py
    --samples."""
    from pathlib import Path
    from backpost import progress, stat_list
    rng = random.Random("progress-sample")
    results = {name: _sample_won(rng, games) for name, games in SAMPLE_GAMES.items()}
    times = _sample_times(rng, SAMPLE_GAMES["3v3"])
    base = progress.band_base(None, 13, SAMPLE_BAND)
    keys = stat_list.listed_keys()
    gaps = dict(zip(rng.sample(keys, 3), (31, 18, 14)))  # three stats a few games do not hold
    trends = {key: sample_trend(key, results["3v3"], times, rng, base, gaps.get(key, 0)) for key in keys}
    out = []
    for name, data in ((SAMPLE_RESULTS, results), (SAMPLE_TRENDS, trends)):
        path = Path(out_dir) / name
        path.write_text(json.dumps(data, separators=(",", ":")) + "\n", encoding="utf-8", newline="\n")
        out.append(path)
    return out


if __name__ == "__main__":  # rewrite the pg_* keys of ui/smoke/progress-setup.fixtures.json (--samples: sample files)
    import sys
    import tempfile
    from pathlib import Path
    repo = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(repo))
    if len(sys.argv) > 1 and sys.argv[1] == "--samples":
        print("wrote", *sample_fixtures(repo / "tests" / "fixtures"))
        sys.exit(0)
    target = repo / "ui" / "smoke" / "progress-setup.fixtures.json"
    spec = json.loads(target.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory() as tmp:
        made = fixtures(tmp)
    keep = {k: v for k, v in spec.items() if not k.startswith("pg") or k in made}
    keep.update(made)
    order = ["_comment", "base", *sorted(made), *[k for k in keep if k not in made and k not in ("_comment", "base", "states")], "states"]
    spec = {k: keep[k] for k in order if k in keep}
    target.write_text(json.dumps(spec, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {len(made)} Progress fixtures to {target}")
