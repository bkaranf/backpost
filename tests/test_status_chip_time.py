"""Local clock times in the Session header (tabStatus.sessionClock) and no close time on the status pill.

One rule for the app's clock times, end to end:
- the Session header (tabStatus.sessionClock: the engine's span, or the run's own clock via localClock) shows the
  session's times on the local clock of the PC's zone, for both stored forms the database holds (UTC '+00:00' and a
  local offset);
- the status pill (tabStatus.tabStatus) never shows a close time: when Rocket League is closed it reads "On" with
  tone "on" and hover text WHY_RL_CLOSED ("On. Rocket League is closed. Click to turn Backpost off."), and Api.status() sends no rl_closed_at.

Both halves run in a fixed zone: the engine in a Python child with TZ in the C runtime form, the page in node with the
IANA name. Both zones differ from UTC and from each other, so a pass never depends on the host's zone.
"""
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from backpost import app_engine, brand

from helpers_node_ts import _HOOKS

ROOT = Path(__file__).resolve().parents[1]
# The engine's hover sentence for live stats down, as Api.status() sends it in `why`
NO_LIVE_WHY = app_engine.PILL_WHY_NO_LIVE_STATS

# The two stored forms of a run: (start, first live match end, close)
FORMS = {
    "utc": ("2026-11-23T14:04:19+00:00", "2026-11-23T14:24:19+00:00", "2026-11-23T15:07:42+00:00"),
    "old": ("2026-09-16T17:22:15-04:00", "2026-09-16T17:42:15-04:00", "2026-09-16T18:36:48-04:00"),
}
# node's IANA name: the same zone in the C runtime form (Python's local zone on Windows; POSIX TZ elsewhere)
ZONES = {"America/Los_Angeles": "PST8PDT", "Asia/Kolkata": "IST-5:30"}
# zone: form: (the engine's UTC offset at the close in minutes, header of a run with no match, header with live matches)
EXPECT = {
    "America/Los_Angeles": {"utc": (-480, "06:04 to 07:07", "06:24 to 07:07"),
                            "old": (-420, "14:22 to 15:36", "14:42 to 15:36")},
    "Asia/Kolkata": {"utc": (330, "19:34 to 20:37", "19:54 to 20:37"),
                     "old": (330, "02:52 to 04:06", "03:12 to 04:06")},
}

# The engine half: for each form, two databases (a run with no match; a run whose last live match ended at the close)
# read through Api.session, exactly the fields the page gets.
ENGINE = r'''
import json, sys
from datetime import datetime
from pathlib import Path
from backpost import app, brand, db, epic
epic.signed_in = lambda: True  # the no-replay line reads the Epic sign-in; this check reads only the clock
root, forms = Path(sys.argv[1]), json.loads(sys.argv[2])
out = {}
for form, (started, first, close) in forms.items():
    out[form] = {"offset_min": datetime.fromisoformat(close).astimezone().utcoffset().total_seconds() / 60}
    for kind, live in (("bare", []), ("live", [first, close])):
        folder = root / form / kind
        folder.mkdir(parents=True)
        con = db.connect(folder / brand.DB_NAME)
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
                    ("2026-09-01T10:00:00+00:00", "2026-09-01T11:00:00+00:00"))
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')", (started, close))
        for i, ended in enumerate(live):
            con.execute("INSERT INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, outcome)"
                        " VALUES (?, ?, '3v3', 13, 3, 1, 1, 'win')", (f"clock-{i}", ended))
        con.commit()
        con.close()
        api = app.Api(None, folder / "reports", folder / "config.yaml")
        page = api.session(2)
        out[form][kind] = {"ok": page.get("ok"), "error": page.get("error"),
                           **{k: page.get(k) for k in ("span", "started_at", "ended_at")}}
print(json.dumps(out))
'''

# The page half: the Session header's clock and the status pill from tabStatus.ts (through the test loader: tabStatus
# imports format.ts)
PAGE = _HOOKS + ("const got = JSON.parse(process.argv[2]);"
        " const res = {zone: Intl.DateTimeFormat().resolvedOptions().timeZone,"
        "  exports: {closedWhen: 'closedWhen' in m, yearForm: 'YEAR_FORM_MS' in m}};"
        " for (const [form, runs] of Object.entries(got)) { res[form] = {};"
        "  for (const kind of ['bare', 'live']) { const r = runs[kind];"
        "   const pill = m.tabStatus({state: 'watching', rl_connected: false, rl_running: false,"
        "    pill: 'on', reason: 'rl_closed'}, 'On');"
        "   res[form][kind] = {chip: pill, header: m.sessionClock(r)}; } }"
        " console.log(JSON.stringify(res));")


def _env(tz: str) -> dict:
    return {**{k: v for k, v in os.environ.items() if k != "TZ"}, "TZ": tz}


def _engine(tmp_path, crt_zone: str) -> dict:
    out = subprocess.run([sys.executable, "-c", ENGINE, str(tmp_path), json.dumps(FORMS)], capture_output=True,
                         text=True, encoding="utf-8", timeout=180, env=_env(crt_zone), cwd=ROOT)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def _page(engine: dict, zone: str) -> dict:
    node = shutil.which("node")
    assert node, "node is not on PATH"
    url = (ROOT / "ui" / "src" / "shell" / "tabStatus.ts").as_uri()
    out = subprocess.run([node, "--input-type=module", "-e", PAGE, url, json.dumps(engine)], capture_output=True,
                         text=True, encoding="utf-8", timeout=60, env=_env(zone), cwd=ROOT)
    assert out.returncode == 0, out.stderr[-1500:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_engine_sends_no_rl_closed_at(tmp_path):
    """Api.status() carries no close time and Api._rl_closed_at is removed."""
    import types
    from backpost import app, app_engine, db
    started, _, close = FORMS["utc"]
    con = db.connect(tmp_path / brand.DB_NAME)
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')", (started, close))
    con.commit()
    con.close()
    sup = types.SimpleNamespace(status=lambda: app_engine.Status(state="watching"))
    api = app.Api(sup, tmp_path / "reports", tmp_path / "config.yaml")
    assert not hasattr(api, "_rl_closed_at")
    assert "rl_closed_at" not in api.status()


@pytest.mark.parametrize("zone", sorted(ZONES))
def test_session_header_local_clock_and_pill_never_shows_close_time(tmp_path, zone):
    """For both stored forms in non-UTC zones: sessionClock matches the local clock (bare run and live span),
    and the status pill never shows a close time (reads On with tone 'on')."""
    engine = _engine(tmp_path, ZONES[zone])
    page = _page(engine, zone)
    assert page["zone"] in (zone, "Asia/Calcutta"), ("node did not take the zone", zone, page["zone"])
    assert page["exports"] == {"closedWhen": False, "yearForm": False}, page["exports"]
    for form, (offset, bare, live) in EXPECT[zone].items():
        got = engine[form]
        assert got["offset_min"] == offset, ("the engine did not run in the zone", zone, form, got["offset_min"])
        for kind in ("bare", "live"):
            assert got[kind]["ok"] is True, (form, kind, got[kind])
        assert got["bare"]["span"] == "" and got["live"]["span"] == live, ("the engine's span", form, got)
        shown = page[form]
        assert shown["bare"]["header"] == bare and shown["live"]["header"] == live, (zone, form, shown)
        for kind in ("bare", "live"):
            pill = shown[kind]["chip"]
            assert pill == {"ok": True, "tone": "on", "why": "On. Rocket League is closed. Click to turn Backpost off.",
                            "text": "On", "small": ""}, (zone, form, kind, pill)
        # the stored clock text (UTC 15:07, -04:00 18:36) is never shown in these zones
        stored = FORMS[form][2][11:16]
        assert all(stored not in s["header"] for s in shown.values()), (zone, form, shown)


def test_pill_states_and_unreadable_session_clock():
    """pill tones, labels and hover texts across all states; sessionClock handles unreadable times."""
    node = shutil.which("node")
    assert node, "node is not on PATH"
    url = (ROOT / "ui" / "src" / "shell" / "tabStatus.ts").as_uri()
    script = _HOOKS + (
        "console.log(JSON.stringify({"
        "  on: m.tabStatus({state: 'watching', rl_running: true, off: false, pill: 'on'}, 'On'),"
        "  rlClosed: m.tabStatus({state: 'watching', rl_running: false, off: false, pill: 'on', reason: 'rl_closed'}, 'On'),"
        "  userOff: m.tabStatus({state: 'off', off: true, pill: 'off', reason: 'user_off'}, 'Off'),"
        "  starting: m.tabStatus({state: 'watching', rl_running: null, off: false, pill: 'starting'}, 'Starting'),"
        "  stopping: m.tabStatus({state: 'stopping', off: true}, 'Stopping'),"
        "  noLive: m.tabStatus({state: 'watching', rl_running: true, reason: 'no_live_stats', fault: true, why: "
        + json.dumps(NO_LIVE_WHY) + "}, 'No live stats'),"
        "  fault: m.tabStatus({state: 'crashed', off: false, fault: true}, 'Backpost stopped'),"
        "  setupProblem: m.tabStatus({state: 'watching', rl_running: true, off: false, pill: 'on'}, 'On', true),"
        "  setupProblemClosed: m.tabStatus({state: 'watching', rl_running: false, off: false, pill: 'on', reason: 'rl_closed'}, 'On', true),"
        "  setupProblemUserOff: m.tabStatus({state: 'off', off: true, pill: 'off', reason: 'user_off'}, 'Off', true),"
        "  bare: m.sessionClock({span: '', started_at: '', ended_at: null}),"
        "  live: m.sessionClock({span: '', started_at: '2026-11-23T14:04:19+00:00', ended_at: 'not a time'}),"
        "}));"
    )
    out = subprocess.run([node, "--input-type=module", "-e", script, url], capture_output=True, text=True,
                         encoding="utf-8", timeout=60, env=_env("Asia/Kolkata"), cwd=ROOT)
    assert out.returncode == 0, out.stderr[-1500:]
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got["on"] == {"ok": True, "tone": "on", "text": "On", "small": "",
                         "why": "On. Rocket League is running. Click to turn Backpost off."}
    assert got["rlClosed"] == {"ok": True, "tone": "on", "text": "On", "small": "",
                               "why": "On. Rocket League is closed. Click to turn Backpost off."}
    assert got["userOff"] == {"ok": False, "tone": "user-off", "text": "Off", "small": "",
                              "why": "Off. You turned Backpost off. Click to turn it on."}
    assert got["starting"] == {"ok": False, "tone": "busy", "text": "Starting", "small": "", "why": ""}
    assert got["stopping"] == {"ok": False, "tone": "busy", "text": "Stopping", "small": "", "why": ""}
    # live stats down hovers the engine's own sentence, as the status gave it
    assert got["noLive"] == {"ok": False, "tone": "fault", "text": "No live stats", "small": "", "why": NO_LIVE_WHY}
    assert got["fault"] == {"ok": False, "tone": "fault", "text": "Backpost stopped", "small": "", "why": ""}
    want_setup = {"ok": False, "tone": "off", "text": "Setup needed", "small": "",
                  "why": "Live match stats are off. Click to open Setup."}
    assert got["setupProblem"] == want_setup
    assert got["setupProblemClosed"] == want_setup
    assert got["setupProblemUserOff"] == got["userOff"]
    assert got["bare"] == "" and got["live"] == "19:34 to now"
