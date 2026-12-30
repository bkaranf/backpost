"""The run's first seconds.

1. Engine: a Stats API connect (the live client connected) makes the replay fetcher check Rocket League at that tick,
   so the run row (rl_sessions 'playing') opens at once, not up to RL_CHECK_S later.
2. App: the Session page with no run yet asks again every 2 s while it shows (a run that starts lands there), and a
   failed run-list read is a failed load, not "No session yet"."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

from backpost import db, replay_fetch

ROOT = Path(__file__).resolve().parents[1]
CONTROLLER = ROOT / "ui" / "src" / "shell" / "controller.ts"


# ---------------------------------------------------------------- 1. engine: the run row at the Stats API connect
def _fetcher(tmp_path, live):
    demos = tmp_path / "Demos"
    demos.mkdir()
    con = db.connect(tmp_path / "backpost.db")
    clock = [0.0]
    f = replay_fetch.ReplayFetcher({}, demos, con, log=lambda _l: None, clock=lambda: clock[0])
    f.in_match = lambda: True
    f.rl_running = lambda: bool(live[0])  # watch mode: client.connected or the strict process probe
    f.rl_started = lambda: None
    f.live_up = lambda: bool(live[0])
    return f, con, clock


def _rows(con):
    return [tuple(r) for r in con.execute("SELECT id, state FROM rl_sessions ORDER BY id")]


def test_connect_opens_the_run_row_at_the_next_tick(tmp_path):
    live = [False]
    f, con, clock = _fetcher(tmp_path, live)
    clock[0] = 1.0
    f.tick(clock[0])  # the first RL check: not running; the next one is RL_CHECK_S later
    assert _rows(con) == []
    live[0] = True  # the Stats API connects 1 s later (RL started)
    clock[0] = 2.0
    f.tick(clock[0])
    assert _rows(con) == [(1, "playing")], "the run row waits for the 5 s RL check instead of the connect"


def test_without_a_connect_the_check_keeps_its_period(tmp_path):
    live = [False]
    f, con, clock = _fetcher(tmp_path, live)
    f.live_up = None  # no live client: only the RL_CHECK_S period
    f.tick(1.0)
    live[0] = True
    f.tick(2.0)
    assert _rows(con) == []
    f.tick(1.0 + replay_fetch.RL_CHECK_S)
    assert _rows(con) == [(1, "playing")]


def test_a_failing_live_probe_is_no_connect(tmp_path):
    live = [False]
    f, con, clock = _fetcher(tmp_path, live)

    def boom():
        raise RuntimeError("x")
    f.live_up = boom
    f.tick(1.0)
    live[0] = True
    f.tick(2.0)  # never raises, and no early check
    assert _rows(con) == []


def test_watch_mode_wires_live_up(tmp_path, monkeypatch):
    """The fetcher the watch mode starts reads the live client's connection as its live_up."""
    from backpost import epic, playback, watcher
    made = []

    class Fetcher:
        def __init__(self, cfg, folder, db_path):
            self.live_up = None
            made.append(self)

        def start(self):
            return self
    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.setattr(epic, "signed_in", lambda: True)
    monkeypatch.setattr(replay_fetch, "ReplayFetcher", Fetcher)
    client = SimpleNamespace(connected=False)
    con = db.connect(tmp_path / "backpost.db")
    assert watcher._start_replay_fetch(SimpleNamespace(), con, tmp_path, client) is made[0]
    assert made[0].live_up() is False
    client.connected = True
    assert made[0].live_up() is True


# ---------------------------------------------------------------- 2. app: the Session page's first answer
def _function(js, name):
    start = js.index("function " + name + "(")
    depth, i = 0, js.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(js[i], 0)
        if depth == 0:
            return js[start:i + 1]
        i += 1


def _session_run(tmp_path, answers):
    """loadSession, pollSession and the strip's poll of controller.ts in node (types stripped by node). `answers`: the
    run list answers in order (then the last again); api.session(id) answers a playing run. Returns the drawn props,
    the poll timers set and the arguments of each api.session call, after each answer."""
    node = shutil.which("node")
    assert node, "node runs the controller check"
    ts = CONTROLLER.read_text(encoding="utf-8")
    script = (
        "type A = any;\n"
        "const SH: A = {page: 'session'};\n"
        "const SX: A = {id: null, seq: 0, timer: 0, data: undefined, failed: false, sign: null, last: undefined};\n"
        "const PG: A = {bands: {}};\n"
        f"const LIST: A[] = {json.dumps(answers)};\n"
        "let calls = 0; const out: A[] = []; let pending: A = null;\n"
        "function takeEmpty(r: A): A { return r; }\n"
        "function drawSession(): void { out.push({draw: SX.failed ? 'failed' : (SX.data ? SX.data.state : 'none')}); }\n"
        # the controller calls the bridge through the wrapper (bridge.ts call, via the controller's ask / need)
        # and stops the chain while the document is hidden; the stubs answer as the wrapper does for a good call.
        "const document: A = {hidden: false};\n"
        "const pageHidden = (): boolean => document.hidden;\n"
        "function bridgeUp(): boolean { return true; }\n"
        "function need(res: A): A { if (!res.ok) throw new Error(res.kind); return res.data; }\n"
        "function ask(name: A, ...args: A[]): A { if (name === 'session') out.push({session: args});"
        " const data = name === 'sessions'"
        " ? LIST[Math.min(calls++, LIST.length - 1)] : {ok: true, id: args[0], state: 'playing'};"
        " return Promise.resolve({ok: true, data}); }\n"
        "(globalThis as A).setTimeout = (fn: A, ms: A) => { pending = fn; out.push({poll: ms}); return 1; };\n"
        "(globalThis as A).clearTimeout = () => { pending = null; };\n"
        # from pollSession's lists (SESSION_BUSY, sessionWaits) to the end of the strip's poll, which it starts
        + ts[ts.index("const SESSION_BUSY"):ts.index("// The 5 s poll starts the 2 s chain")]
        + _function(ts, "loadSession") + "\n"
        "async function main() { loadSession(); for (let i = 0; i < 6; i++) { await new Promise(r => setImmediate(r));"
        " if (pending && i % 2 === 1) { const f = pending; pending = null; f(); } }"
        " out.push({page: 'left'}); SH.page = 'home'; loadSession(); await new Promise(r => setImmediate(r));"
        " console.log(JSON.stringify(out)); }\nmain();\n")
    path = tmp_path / "session_poll.mts"
    path.write_text(script, encoding="utf-8")
    run = subprocess.run([node, str(path)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert run.returncode == 0, run.stderr[-2000:]
    return json.loads(run.stdout)


def test_no_run_yet_is_asked_again_and_the_run_lands(tmp_path):
    none = {"ok": True, "sessions": []}
    playing = {"ok": True, "sessions": [{"id": 1, "state": "playing"}]}
    out = _session_run(tmp_path, [none, playing])
    assert out[:2] == [{"draw": "none"}, {"poll": 5000}], out  # "No session yet" polls again in 5 s
    assert {"draw": "playing"} in out, out  # the run that started lands on the page


def test_only_the_shown_session_page_follows_a_closing_run(tmp_path):
    """The approved plan for the match strip: the engine's status is read "during visible closing only"."""
    out = _session_run(tmp_path, [{"ok": True, "sessions": [{"id": 1, "state": "playing"}]}])
    calls = [step["session"] if "session" in step else None for step in out if "session" in step or "page" in step]
    left = calls.index(None)
    assert left and calls[:left] == [[1, None, None, True]] * left and calls[left + 1:] == [[1, None, None, False]], calls


def test_a_failed_list_read_is_a_failed_load(tmp_path):
    out = _session_run(tmp_path, [{"ok": False, "error": "Matches didn't load. Try again."}])
    assert out[0] == {"draw": "failed"}, out
