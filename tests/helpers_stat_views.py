"""Shared builders for the stat view tests (test_session_usual, test_band_position, test_records): a database
with the owner's games and their site-set stat rows, and a band baseline file. Run as a script, it writes the stat view
blocks of the ui smoke fixtures from a made-up history (fixture_blocks) to the path given (default:
stat_view_blocks.json in the current folder; run with the repo on PYTHONPATH)."""
import json
from datetime import datetime, timedelta

import helpers_band_file as band_file
from backpost import db, rank_benchmarks, site_stats, stat_list, stats_store

ME = "Epic:me"
NOW = datetime(2026, 11, 16, 21, 0, 0)


def at(days: float = 0.0, hours: float = 0.0) -> datetime:
    """A local time `days` and `hours` before NOW."""
    return NOW - timedelta(days=days, hours=hours)


def game(con, when: datetime, values: dict, playlist: int = 11, won: bool = True, score=(3, 1), n: int = 0,
         player: str = ME, source: str = site_stats.SOURCE) -> int:
    """One games row of `player` at `when` and its stat rows ({stored key: value} under `source`, site_aligned by
    default), with a play time of 300 s, which leaves a per-five-minute stat at its stored total. Returns its id."""
    key = f"G-{playlist}-{when:%Y%m%d%H%M%S}-{n}"
    stamp = when.strftime("%Y-%m-%d %H-%M-%S")
    gid = db.insert_game(con, dict(path=f"{key}.replay", player_id=player, played_at=stamp, playlist_id=playlist,
                                   team_size=2 if playlist == 11 else 3, duration_s=300.0, won=int(won),
                                   own_score=score[0], opp_score=score[1], active_seconds=290.0, game_key=key))
    if values:
        rows = {source: [{"player": player, "key": k, "value": float(v), "is_owner": True} for k, v in values.items()]}
        rows.setdefault(site_stats.SOURCE, []).append(
            {"player": stats_store.MATCH_PLAYER, "key": stat_list.PLAY, "value": 300.0})
        for src, got in rows.items():
            stats_store.write_stats(con, key, got, src, "t", played_at=stamp)
    con.commit()
    return gid


def band(tmp_path, monkeypatch, cells: dict, playlist: int = 11, name: str = "champion"):
    """A baseline file holding `cells` ({site key: {median, p25, p75}}) for one playlist; the own band is `name`."""
    band_file.own_rank(monkeypatch, name)
    path = tmp_path / "site_baseline.json"
    path.write_text(json.dumps({"playlists": {str(playlist): {name: {"n_replays": 100, "stats": {
        k: {**v, "n": 400} for k, v in cells.items()}}}}}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    return path


class HeldLoad:
    """A stand-in for stat_views._read_games that runs the real load and counts each call. The first call keeps its
    result until `release` is set (or raises `fail` then), so a test can start other callers while that load
    is in flight. `started` is set when the first call has its result."""

    def __init__(self, real, fail: Exception | None = None):
        import threading
        self.real, self.fail, self.calls = real, fail, 0
        self.started, self.release, self._lock = threading.Event(), threading.Event(), threading.Lock()

    def __call__(self, con):
        with self._lock:
            self.calls += 1
            first = self.calls == 1
        games = self.real(con)
        if first:
            self.started.set()
            self.release.wait(30)
            if self.fail is not None:
                raise self.fail
        return games


class SeenWaits:
    """A stand-in for stat_views._Load that builds the real one and sets `waiting` when a caller starts to wait for
    it, so a test lets a held load go on only once another caller waits for it."""

    def __init__(self, real):
        import threading
        self.real, self.waiting = real, threading.Event()
        seen = self.waiting

        class Done(threading.Event):
            def wait(self, timeout=None):
                seen.set()
                return super().wait(timeout)

        self._done = Done

    def __call__(self, stamp):
        load = self.real(stamp)
        load.done = self._done()
        return load


def in_thread(work):
    """Run `work()` on a thread of its own (a pywebview page call). Returns (thread, out): out["value"] or
    out["error"] once the thread ends."""
    import threading
    out: dict = {}

    def run():
        try:
            out["value"] = work()
        except Exception as exc:  # the test reads it from out
            out["error"] = exc

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, out


# ---------------------------------------------------------------- the smoke fixtures (python tests/helpers_stat_views.py)

COUNTS = frozenset({"core.goals", "core.shots", "core.saves", "core.assists", "core.score", "demo.inflicted",
                    "demo.taken", "boost.count_collected_big", "boost.count_stolen_big", "boost.count_stolen_small",
                    "movement.count_powerslide", "positioning.goals_against_while_last_defender"})


def _values(cells: dict, rnd, shift: float = 0.0) -> dict:
    """Plausible values of every key of a band cell: the median plus a spread of the middle half; counts whole."""
    out = {}
    for key, c in cells.items():
        spread = (c["p75"] - c["p25"]) or max(abs(c["median"]) * 0.2, 1.0)
        v = max(0.0, c["median"] + spread * (rnd.gauss(0, 0.6) + shift))
        if "percent" in key:
            v = min(v, 100.0)
        out[key] = float(round(v)) if key in COUNTS else round(v, 3)
    return out


def fixture_blocks(path) -> dict:
    """The stat view blocks over a made-up history (values drawn around the shipped baseline's Champion cells): 45
    ranked 2v2 and 20 ranked 3v3 games over 50 days, then a 5-game 2v2 session two hours before NOW whose fourth game
    sets a new highest score and goals. Returns {usual, band, band_none, records, new}."""
    import random
    from backpost import stat_views
    rank_benchmarks.current_rank = lambda con, playlist, player_id=None: band_file.rank_reading(playlist)
    stat_views._CACHE.clear()
    rnd = random.Random(52)
    base = stat_list.baseline_data() or {}
    cell = {pl: {k: v for k, v in base["playlists"][str(pl)]["champion"]["stats"].items() if k in stat_list.SHOWN}
            for pl in (11, 13)}
    con = db.connect(path)
    for i in range(45):
        game(con, at(days=1 + i * 50 / 45, hours=3), _values(cell[11], rnd), won=i % 3 != 0,
             score=(3, 1) if i % 3 else (1, 2), n=i)
    for i in range(20):
        game(con, at(days=1.5 + i * 2.4), _values(cell[13], rnd), playlist=13, won=i % 2 == 0, n=100 + i)
    session = []
    for i in range(5):
        v = _values(cell[11], rnd, shift=0.9)
        if i == 3:
            v.update({"core.score": 1123.0, "core.goals": 6.0, "core.shots": 9.0})
        score = (6, 7) if i == 3 else (3, 2) if i in (0, 1, 4) else (1, 3)
        session.append(game(con, at(hours=2 - i * 0.35), v, won=i in (0, 1, 4), score=score, n=200 + i))
    now = NOW.astimezone()
    out = {"usual": stat_views.session_usual(con, session),
           "band": stat_views.band_position(con, "2v2", "last20", now=now),
           "band_none": stat_views.band_position(con, "2v2", "30d", now=now + timedelta(days=90)),
           "new": stat_views.new_highest(con, [session[3]])}  # Your highest (records) left
    con.close()
    return out


if __name__ == "__main__":
    import sys
    import tempfile
    from pathlib import Path
    repo = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(repo))
    with tempfile.TemporaryDirectory() as tmp:
        made = fixture_blocks(Path(tmp) / "stat_views.db")
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "stat_view_blocks.json")
    target.write_text(json.dumps(made, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {target}: usual {made['usual']['state']} ({len(made['usual']['rows'])} rows), band "
          f"{made['band']['state']} ({made['band']['total']} stats), new {[n['label'] for n in made['new']]}")
