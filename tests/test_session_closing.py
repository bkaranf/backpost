"""Session closing states over a 12-game ranked session. Previously, the Session page kept "Playing now" with every row
"Replay pending" for the whole 36 s report build after Rocket League closed, and the status pill showed the close time
in UTC (15:07 for 10:07 local).

- The page's answer (app.session_detail) at each step of a 12-match, 12-replay close, with an injected Rocket League
  check (rl_up) and an injected clock (now): playing, then "closing" as soon as the app's own check finds no game (the
  engine's row is still 'playing' for its close debounce), fetching, analysing with "done of total" as each replay
  becomes a game (3 skipped as too short stay in the total), ready. Never "playing" once the game is closed.
- Api.session asks the fresh check (opener.fresh_checks()) and only while the newest run is 'playing'.
- The usual card's fill (app._stats_fill, app._usual_filling): it shows while the per-game stat rows still come.
- The pill (ui/src/shell/tabStatus.ts) in node with TZ=America/Chicago: local time, not UTC.
- The page itself (tools/ui_session_close.mjs, the built bundle in a real browser engine; slow tier): it follows the
  run with no reload, a stalled read does not stop it, a hidden start does not freeze it.
"""
import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import brand

from helpers_node_ts import _HOOKS

ROOT = Path(__file__).resolve().parents[1]
OWNER = "Epic:b81own"
START = datetime(2026, 11, 23, 13, 14, 0, tzinfo=timezone.utc)
CLOSED = datetime(2026, 11, 23, 15, 7, 42, tzinfo=timezone.utc)  # the exit seen (rl_sessions.ended_at)
SKIPPED = {4, 7, 11}  # three replays too short (skipped), never games


def _iso(d: datetime) -> str:
    return d.astimezone(timezone.utc).isoformat(timespec="seconds")


def _guid(i: int) -> str:
    return f"AB{i:030d}"


def _end(i: int) -> datetime:
    return START + timedelta(minutes=10 + 8 * i)


@pytest.fixture
def run(tmp_path, monkeypatch):
    """A run of 12 live matches (ranked 2v2) left 'playing'; the steps below move it as the engine does."""
    from backpost import app, db, epic
    monkeypatch.setattr(epic, "signed_in", lambda: True)  # signed in: no Sign in line on the page
    con = db.connect(tmp_path / brand.DB_NAME)
    sid = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                      (_iso(START),)).lastrowid
    for i in range(12):
        won = int(i % 2 == 0)
        db.insert_match(con, _guid(i), _iso(_end(i)), "2v2", 11, 3 if won else 1, 2, won, "win" if won else "loss",
                        "rules")
    con.commit()
    demos = tmp_path / "demos"
    demos.mkdir()
    reports = tmp_path / "reports"
    clock = [CLOSED - timedelta(seconds=30)]

    def page(rl_up):
        return app.session_detail(con, sid, reports, rl_up=lambda: rl_up, now=clock[0].astimezone())

    def set_row(state, ended=None):
        con.execute("UPDATE rl_sessions SET state = ?, ended_at = COALESCE(?, ended_at) WHERE id = ?",
                    (state, ended, sid))
        con.commit()

    def fetch_all():
        for i in range(12):
            path = demos / f"{_guid(i)}.replay"
            path.write_bytes(b"replay")
            con.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                        (_guid(i), _iso(CLOSED + timedelta(seconds=8)), str(path)))
        con.commit()

    def analyse(i):
        from backpost.metrics import METRICS
        path = demos / f"{_guid(i)}.replay"
        if i in SKIPPED:
            db.mark_replay(con, path, "skipped", "too short: 131s < 180s", None)
        else:
            won = int(i % 2 == 0)
            row = {m: 1.0 for m in METRICS}
            row.update(path=str(path), player_id=OWNER, played_at=f"{_end(i) - timedelta(minutes=5):%Y-%m-%d %H-%M-%S}",
                       playlist_id=11, team_size=2, duration_s=300.0, won=won, own_score=3 if won else 1, opp_score=2,
                       active_seconds=290.0)
            gid = db.insert_game(con, row)
            db.mark_replay(con, path, "game", None, gid)
            db.link_match(con, _guid(i), gid, 11)
        con.commit()

    yield SimpleNamespace(con=con, sid=sid, clock=clock, page=page, set_row=set_row, fetch_all=fetch_all,
                          analyse=analyse)
    con.close()


def _replays(d) -> int:
    return sum(1 for c in d["cards"] if c.get("replay"))


def test_twelve_replay_close_page_state_at_each_step(run):
    """The close step by step on a UTC clock: 15:07:41 live: disconnected; the app's check sees no game; 15:07:46 the
    row goes 'fetching'; 15:07:50 replays: fetched 12; one replay after another; 15:08:18 ready. At each step: what
    the page gets. Before this change the page got 'playing' until the row moved (debounce plus the fetcher's tick),
    and the page said "Playing now" with Rocket League closed."""
    from backpost import app
    steps = []
    # in game: Rocket League up, 12 matches listed, every one waiting for its replay
    d = run.page(rl_up=True)
    assert d["state"] == "playing" and d["progress"] is None and len(d["cards"]) == 12 and _replays(d) == 0, d["state"]
    steps.append(("in game", d["state"]))
    # Rocket League closed; the engine's row is still 'playing' (its 3 s close debounce): the page shows the close
    run.clock[0] = CLOSED + timedelta(seconds=1)
    d = run.page(rl_up=False)
    assert d["state"] == "closing", ("Rocket League closed but the page still gets 'playing'", d["state"])
    assert d["progress"] == {"text": brand.REPLAYS_DOWNLOADING, "done": 0, "total": 12}, d["progress"]
    assert len(d["cards"]) == 12, "the matches stay listed"
    steps.append(("closed, row playing", d["state"]))
    # an unknown answer counts as running: the page never claims a close it did not see
    assert run.page(rl_up=True)["state"] == "playing"
    # 15:07:46: the engine ends the run (ended_at = the exit seen) and starts the close fetch
    run.clock[0] = CLOSED + timedelta(seconds=4)
    run.set_row("fetching", _iso(CLOSED))
    d = run.page(rl_up=False)
    assert (d["state"], d["progress"]["done"], d["progress"]["total"]) == ("fetching", 0, 12), d["progress"]
    steps.append(("fetching", d["state"]))
    # 15:07:50: 12 replays fetched; the fetcher hands the run to analysing: 0 of 12
    run.clock[0] = CLOSED + timedelta(seconds=8)
    run.fetch_all()
    run.set_row("analysing")
    d = run.page(rl_up=False)
    assert (d["state"], d["progress"]["done"], d["progress"]["total"]) == ("analysing", 0, 12), d["progress"]
    steps.append(("fetched 12", (0, 12)))
    # one replay after another (about 3 s each): the count and the rows follow; a skipped replay stays in the total
    done = skipped = 0
    for n, i in enumerate((11, 10, 9, 8, 7, 6, 5, 4, 3, 2, 1, 0), start=1):
        run.clock[0] = CLOSED + timedelta(seconds=8 + 3 * n)
        run.analyse(i)
        skipped += i in SKIPPED
        done += i not in SKIPPED
        d = run.page(rl_up=False)
        assert d["state"] == "analysing", d["state"]
        assert (d["progress"]["done"], d["progress"]["total"]) == (done, 12), (i, d["progress"])
        assert _replays(d) == done and len(d["cards"]) == 12, (i, _replays(d), len(d["cards"]))
        steps.append((f"replay {n}", (done, 12)))
    assert (done, skipped) == (9, 3)
    # 15:08:18: ready (watcher._session_ready): no progress panel, 9 replay rows and 3 matches without one
    run.clock[0] = CLOSED + timedelta(seconds=36)
    run.set_row("ready")
    d = run.page(rl_up=False)
    assert d["state"] == "ready" and d["progress"] is None and _replays(d) == 9 and len(d["cards"]) == 12, d["state"]
    steps.append(("ready", d["state"]))
    assert not [s for s in steps[1:] if s[1] == "playing"], ("never 'playing' once the game closed", steps)


def test_closing_only_for_the_newest_playing_run(run):
    """'closing' is the newest session's 'playing' run with the game closed: a closed run keeps its own state, and an
    answer with no check (rl_up None: callers before the check, the tests' direct reads) keeps 'playing'."""
    from backpost import app
    assert run.page(rl_up=False)["state"] == "closing"
    assert app.session_detail(run.con, run.sid, Path("reports"))["state"] == "playing"
    run.set_row("fetching", _iso(CLOSED))
    assert run.page(rl_up=False)["state"] == "fetching"
    # a newer run opened (Rocket League started again): the older run is not the newest; the new one plays
    run.con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                    (_iso(CLOSED + timedelta(hours=2)),))
    run.con.commit()
    assert run.page(rl_up=False)["state"] == "fetching"


def test_api_session_asks_the_fresh_rocket_league_check(tmp_path, monkeypatch):
    """Api.session hands session_detail the fresh check inside fresh_checks() (a held handle of the game answers its exit
    at once; else a new snapshot, not the 5 s shared answer), and asks it only while the newest run is 'playing'."""
    from backpost import app, db, opener
    root = tmp_path / "data"
    root.mkdir()
    con = db.connect(root / brand.DB_NAME)
    sid = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                      (_iso(START),)).lastrowid
    con.commit()
    con.close()
    asked = []

    def check():
        asked.append(opener._forced_fresh())
        return False

    monkeypatch.setattr(opener, "rl_up_or_unknown", check)
    api = app.Api(SimpleNamespace(), root / "reports", root / "config.yaml")
    d = api.session(sid)
    assert d["state"] == "closing" and asked == [True], (d.get("state"), d.get("error"), asked)
    con = db.connect(root / brand.DB_NAME)
    con.execute("UPDATE rl_sessions SET state = 'ready', ended_at = ? WHERE id = ?", (_iso(CLOSED), sid))
    con.commit()
    con.close()
    assert api.session(sid)["state"] == "ready" and asked == [True], "a closed run asks no process check"


def test_stats_fill_with_an_injected_clock(run):
    """The usual card's fill: n of the analysed games hold stat rows, m can hold them. `filling` while the run is open
    or ended under STATS_FILL_S before `now`; None when all are in. Before any game holds stat rows the card still
    shows (state "filling", n 0); after STATS_FILL_S with none, no card."""
    from backpost import app, focus
    run.set_row("fetching", _iso(CLOSED))
    run.fetch_all()
    for i in range(12):
        run.analyse(i)
    run.set_row("ready")
    end = focus.stored_local(_iso(CLOSED))
    games = focus.run_games(run.con, _iso(START), _iso(CLOSED))
    ids = [g["id"] for g in games]
    assert len(ids) == 9
    assert app._stat_game_counts(run.con, ids) == {"1v1": 0, "2v2": 9, "3v3": 0}  # 1v1 is ranked
    soon, late = end + timedelta(seconds=30), end + timedelta(seconds=app.STATS_FILL_S + 1)
    assert app._stats_fill(run.con, {"mode": "2v2", "games": 5}, ids, end, soon) == {"n": 5, "m": 9, "filling": True}
    assert app._stats_fill(run.con, {"mode": "2v2", "games": 5}, ids, end, late) == {"n": 5, "m": 9, "filling": False}
    assert app._stats_fill(run.con, {"mode": "2v2", "games": 5}, ids, None, late)["filling"] is True, "an open run fills"
    assert app._stats_fill(run.con, {"mode": "2v2", "games": 9}, ids, end, soon) is None, "all in: no fill"
    assert app._stats_fill(run.con, {"mode": "1v1", "games": 0}, ids, end, soon) is None
    # no stat rows yet (the per-game stats run after the report): the card shows with its fill line only
    run.clock[0] = soon
    usual = run.page(rl_up=False)["usual"]
    assert usual and usual["state"] == "filling" and usual["mode"] == "2v2" and usual["rows"] == [], usual
    assert usual["fill"] == {"n": 0, "m": 9, "filling": True} and usual["words"]["usual_title"], usual
    run.clock[0] = late
    assert run.page(rl_up=False)["usual"] is None, "no stat rows came in STATS_FILL_S: no card"
    assert app._usual_filling(run.con, [], end, soon) is None, "no game that can hold stat rows: no card"


def test_pill_shows_the_close_in_local_time():
    """The tab bar's pill (tabStatus.ts) run in node with TZ=America/Chicago. Rocket League closed
    reads On with the green dot (tone on) and the closed hover text, and the pill shows no close time any more (a stored
    close in UTC is not read). localClock stays the Session header's local clock (CST, UTC-6)."""
    node = shutil.which("node")
    assert node, "node is not on PATH"
    script = _HOOKS + ("const s = {state: 'watching', rl_connected: false, rl_running: false, pill: 'on',"
              " reason: 'rl_closed', rl_closed_at: '2026-11-23T15:07:42+00:00'};"
              "console.log(JSON.stringify([m.tabStatus(s, 'On'),"
              " m.tabStatus({...s, rl_connected: true, rl_running: true, pill: 'on', reason: null}, 'On'),"
              " m.tabStatus({state: 'stopped'}, 'Stopped'), m.localClock('2026-11-25T23:59:00+00:00'),"
              " m.localClock('not a time'), m.localClock(null)]));")
    url = (ROOT / "ui" / "src" / "shell" / "tabStatus.ts").as_uri()
    env = {**os.environ, "TZ": "America/Chicago"}
    out = subprocess.run([node, "--input-type=module", "-e", script, url], capture_output=True, text=True,
                         encoding="utf-8", timeout=60, env=env, cwd=ROOT)
    assert out.returncode == 0, out.stderr[-1500:]
    import json
    closed, up, other, late, bad, none = json.loads(out.stdout.strip().splitlines()[-1])
    assert closed == {"ok": True, "tone": "on", "text": "On", "small": "",
                      "why": "On. Rocket League is closed. Click to turn Backpost off."}, ("On, no close time", closed)
    assert not re.search(r"\d", closed["text"] + closed["why"]), ("no clock on the pill", closed)
    assert up["text"] == "On" and up["tone"] == "on" and other["text"] == "Stopped", (up, other)  # On
    assert late == "17:59" and bad == "" and none == "", (late, bad, none)
