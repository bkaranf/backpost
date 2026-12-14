"""Tests of the Session page and the Matches list."""
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
import re
import os
import pytest
from rulings import CHEVRON_CHARS


# --- app ---
# the app pages (backpost/static/app). The Session page's playing state is a still note (no moving
# bar), Settings lists the two in-game shortcuts, and Home's error bar names the data-folder fix. The JavaScript runs
# in node on a minimal fake DOM (the approach of helpers_session_close.py). the Session page is a React surface,
# checked on its smoke states (ui/smoke/session.fixtures.json, drawn by tools/ui_smoke_pages.mjs); and on the
# Session and Settings pages as drawn here (tests/ui_render.py), not their sources.
APP = Path(__file__).resolve().parents[1] / "backpost" / "static" / "app"
PLAYING_TEXT = "All stats come when you close Rocket League."  # one line
PLAYING_EMPTY = "No matches finished yet. Each match you finish is listed here."


REPO = APP.parents[2]


def _session_states():
    """the Session page's smoke states (drawn by tools/ui_smoke_pages.mjs in the gate's ui smoke step)."""
    return json.loads((REPO / "ui" / "smoke" / "session.fixtures.json").read_text(encoding="utf-8"))["states"]


def _session_answer(st):
    """The api.session answer a state sets: a named answer of the fixture file ("@ready") with the state's `merge`
    keys laid over it."""
    spec = json.loads((REPO / "ui" / "smoke" / "session.fixtures.json").read_text(encoding="utf-8"))
    value = st["set"]["session"]
    if isinstance(value, str) and value.startswith("@"):
        value = spec[value[1:]]
    return {**value, **(st.get("merge") or {}).get("session", {})}


def test_session_playing_is_a_still_note():
    # The renderProgress run on a fake DOM is gone: app.js draws no Session page; the state panel is
    # Session.tsx's Progress, and each state is a row of ui/smoke/session.fixtures.json
    states = _session_states()
    for name, hint in (("playing-empty", f" {PLAYING_EMPTY}"), ("playing-some", "")):
        st = states[name]
        assert _session_answer(st)["state"] == "playing" and st["still"] is True, name
        assert st["expect"]["#s-progress"] == f"Playing now {PLAYING_TEXT}{hint}", st["expect"]
        assert st["count"]["#s-progress .sx-bar"] == 0, ("no bar while Rocket League runs", st["count"])
    assert states["playing-empty"]["attr"]["#s-progress"]["data-state"] == "playing"
    assert states["playing-empty"]["expect"]["#s-progress-hint"] == PLAYING_EMPTY
    # the closed run keeps its progress bar: downloading moves, analysing fills
    fetching, analysing = states["fetching"], states["analysing"]
    # from the close to the run ready the page says the report is being built, with the replay count when known
    assert fetching["expect"]["#s-progress"] == "Rocket League closed Downloading your replays", fetching["expect"]
    assert fetching["attr"]["#s-progress"]["data-state"] == "indeterminate" and fetching["count"]["#s-progress .sx-bar"] == 1
    assert analysing["expect"]["#s-progress"] == "Rocket League closed Reading replays: 2 of 5"
    assert analysing["attr"]["#s-progress [role=progressbar]"] == {"aria-valuenow": "2", "aria-valuemax": "5"}
    assert states["ready"]["expect"]["#s-progress"] is None, "a ready run shows a state panel"


# --- session matches surfaces ---
# the Session page and the Matches list with its rail are React surfaces.
#
# the pins on the page, the controller and the surface sources left; the two pages as drawn are checked in
# test_session_page_slow.py (tests/ui_render.py over the states of ui/smoke/session.fixtures.json and
# ui/smoke/matches.fixtures.json). The checks here read the smoke fixtures (data) only.
REPO_session_matches_surfaces = Path(__file__).resolve().parents[1]
HOSTILE = "<b>x</b>"


def read(path):
    data = path.read_bytes()
    assert b"\r" not in data, f"{path.relative_to(REPO_session_matches_surfaces)} has CR line endings"
    return data.decode("utf-8")


def spec(name):
    return json.loads(read(REPO_session_matches_surfaces / "ui" / "smoke" / f"{name}.fixtures.json"))


def answer(data, st, name):
    """The api answer a state sets: a whole answer, or a named one of the file ("@ready"), with the state's `merge`
    keys laid over it (as tools/ui_smoke_pages.mjs builds it)."""
    value = st["set"][name]
    if isinstance(value, str) and value.startswith("@"):
        value = data[value[1:]]
    return {**value, **(st.get("merge") or {}).get(name, {})}


def texts(states):
    """Every expected text of the states, their steps and their `min` blocks."""
    out = []

    def take(block):
        out.extend(v for v in (block.get("expect") or {}).values() if v)
        if block.get("min"):
            take(block["min"])

    for st in states.values():
        take(st)
        for step in st.get("steps") or []:
            take(step.get("then") or {})
    return out


def test_session_fixtures_cover_every_state():
    data = spec("session")
    states = data["states"]
    need = ("loading", "none", "only-empty-runs", "call-fails", "refused", "playing-empty", "playing-some", "voiced-notes",
            "fetching", "analysing", "stalled", "close-failed", "ready", "ready-by-id",
            "ready-no-pattern", "ready-clean-sheets", "non-ranked", "long", "many", "load-fails-later",
            "usual", "usual-sort", "usual-thin", "usual-1v1", "games-thin", "games-many")
    assert not [n for n in need if n not in states], f"session.fixtures.json lacks {[n for n in need if n not in states]}"
    none = "No session yet Your session shows here when you close Rocket League."
    assert states["only-empty-runs"]["expect"]["#s-none"] == none  # "none" is drawn: test_session_page_slow.py
    # no page h1 on a tab page: no "Session" title before the answer (the shell's tab names the page)
    assert states["loading"]["expect"] == {"#s-title": None, ".sx-loading": "Loading the session", "#s-none": None,
                                           "#s-error": None, "#s-board": None}
    failed = "Couldn't open this session. Backpost tries again."
    assert states["call-fails"]["expect"]["#s-none"] is None and states["refused"]["expect"]["#s-none"] is None
    # playing now is a still state that says the review comes after Rocket League closes:
    # no bar of any kind, nothing moves
    # (the sentence of both: test_session_playing_is_a_still_note)
    for name in ("playing-empty", "playing-some"):
        st = states[name]
        assert st["still"] is True and st["count"]["#s-progress .sx-bar"] == 0, name
        assert answer(data, st, "session")["state"] == "playing"
    assert states["playing-empty"]["attr"]["#s-progress"] == {"data-state": "playing", "role": "status"}
    assert states["playing-empty"]["expect"]["#s-res"] is None
    # while playing the record shows once, as the title; its game count joins the caption; the right side keeps the chips
    some = states["playing-some"]["expect"]
    assert some["#s-title"] == "1W 1L" and some["#s-when"].endswith("2 games so far") and "1W 1L" not in some["#s-res"]
    # a live row of the session's matches opens Matches with that match in the match pane (no
    # details under a table row, no tabs)
    opened = states["playing-some"]["steps"][0]["then"]
    assert opened["page"] == "matches" and opened["attr"] == {"#m-live": {"data-live": "LIVE0101"}}, opened
    assert opened["count"] == {"#m-live": 1, "#m-tabs": 0, ".ml-detail": 0} and opened["expect"] == {"#m-live #m-result": "Win 3-1"}
    # an old answer's voiced note is not read; the row keeps the note as sent
    assert states["voiced-notes"]["expect"]["#s-matches .sx-game:nth-child(1)"].endswith("Replay coming")
    # the close pipeline: a moving piece only while downloading with no total; a bar with a value while analysing
    assert states["fetching"]["attr"]["#s-progress"]["data-state"] == "indeterminate" and "still" not in states["fetching"]
    assert states["analysing"]["attr"]["#s-progress [role=progressbar]"] == {"aria-valuenow": "2", "aria-valuemax": "5"}
    for name in ("stalled", "close-failed"):
        assert states[name]["attr"]["#s-progress"]["data-state"] == "failed" and states[name]["count"]["#s-progress .sx-bar"] == 0, name
    assert states["close-failed"]["count"]["#s-progress .ui-ico"] == 1, "the failed close has no mark beside its words"
    # ready: the record as the title (no pattern headline), the caption the run's day and clock (no goals-against
    # count), a chip per playlist, Keep, the games; no goals-against card
    ready = states["ready"]
    exp = ready["expect"]
    assert exp["#s-fix"] is None  # no Fix line
    assert "4W 2L" not in exp["#s-res"]  # the record shows once, as the title
    assert "#s-board .sx-goals" in exp and exp["#s-board .sx-goals"] is None, "the goals-against card is back"
    flat = json.dumps(data, ensure_ascii=False)
    for gone in (".sx-goal", ".sx-also", "#s-more", "goals_against", "ga_total", "ga_tagged", "early_read", '"patterns"'):
        assert gone not in flat.replace(".sx-goals", ""), f"session.fixtures.json still holds {gone}"
    assert exp["#s-board .sx-keep"] is None  # the bottom card "Most often above the median" left
    assert "#s-watch-all" not in exp  # Watch all left with the clips
    steps = ready["steps"]
    assert "sx-clip" not in json.dumps(ready)
    assert steps[-1]["then"] == {"page": "matches", "calls": {"match": [[206]]}}, "a game row does not open the match view"
    assert states["ready-by-id"]["open"] == "session:7" and states["ready-by-id"]["calls"]["session"][-1] == [7], "backpostOpenSession(7) asks for another run"
    plain = states["ready-no-pattern"]["expect"]
    assert plain["#s-title"] == "1W 1L" and "1W 1L" not in plain["#s-res"] and plain["#s-fix"] is None
    assert plain["#s-when"] == "Session Thu 15 Oct 20:42 to 21:36"
    assert states["ready-clean-sheets"]["expect"]["#s-board .sx-keep"] is None
    # notes for matches outside the ranked playlists: listed with their note, no record, rows that open nothing
    other = states["non-ranked"]
    assert other["expect"]["#s-res"] is None and other["expect"]["#s-progress"] is None
    assert other["count"] == {"#s-matches button": 1, "#s-matches div.sx-game-row": 2}
    # long strings wrap; a name with markup in it shows as its own characters
    long_ = states["long"]
    long_data = json.dumps(answer(data, long_, "session"))
    # the Keep card (its long unbroken stat label) left; the markup name still shows as text
    assert HOSTILE in long_data and long_["expect"]["#s-board .sx-keep"] is None
    shown = " ".join(texts({"long": long_}))
    assert shown.count(HOSTILE) >= 3, f"the long state shows the markup name {shown.count(HOSTILE)} times"  # 5 -> 3, the goal cards left
    assert states["many"]["count"] == {"#s-matches .sx-game": 14}
    later = states["load-fails-later"]["steps"]
    assert later[0]["then"]["expect"] == {"#s-error": failed, "#s-title": "4W 2L"} and later[1]["then"]["expect"]["#s-error"] is None
    assert not re.search(rf"[>{CHEVRON_CHARS}]\s|\d\.\d+%|\bundefined\b|\bNaN\b", " ".join(texts(states)).replace(HOSTILE, "")), (
        "a fixture expects a chevron, a decimal percent or a missing value")


def test_matches_fixtures_cover_every_state():
    data = spec("matches")
    states = data["states"]
    need = ("loading", "empty", "error", "call-fails", "populated", "live-open", "voiced-notes", "no-rank-reference",
            "two-ranks", "long", "many", "not-counted", "no-lengths", "error-keeps-list", "rail", "rail-long",
            "rail-many", "rail-no-hits", "rail-error")
    assert not [n for n in need if n not in states], f"matches.fixtures.json lacks {[n for n in need if n not in states]}"
    assert states["loading"]["expect"]["#no-matches"] is None
    assert states["empty"]["expect"]["#m-list [role=status]"] is None and states["empty"]["expect"]["#m-sessions"] is None
    # a failed load says so and never reads as "no games yet"
    # no page h1 "Matches" (the shell's tab names the page)
    # one text for a failed list, whatever the engine said, with a Try again button
    failed = "Matches could not be loaded. Try again"
    assert [states["error"]["expect"][k] for k in (".ml-title", "#no-matches", "#m-sessions")] == [None] * 3
    assert states["call-fails"]["expect"]["#no-matches"] is None
    retry = states["call-fails"]["steps"][0]
    assert retry["click"] == "#m-retry" and retry["then"] == {"expect": {"#m-list-error": None},
                                                              "count": {"#m-sessions [data-game]": 6}}
    pop = states["populated"]
    row = "#m-sessions .ml-sess:nth-of-type(1) .ml-item:nth-child(%d)"
    exp = pop["expect"]
    # the page's sentences are drawn against these rows (test_session_page_slow.py)
    assert "#m-pts-h" not in exp and "#m-legend-text" not in exp
    # no side mark (no dot, no ring); the difference's colour is its side's (stat-side.css)
    assert not [k for k in pop["attr"] if ".ml-mk" in k], pop["attr"]
    steps = pop["steps"]
    # no search box, so no typed step
    assert not [s for s in steps if s.get("fill")], steps
    # the list is one framed box; the header row and first day sit inside it
    assert pop["framed"] == ["#m-sessions"] and pop["inside"] == {"#m-sessions .ml-thead": "#m-sessions", "#m-sessions .ml-sess:nth-of-type(1)": "#m-sessions"}
    # the strip stays under a playlist filter and draws that playlist's games with the engine's label
    assert steps[0]["click"] == '#m-list .m-mode [data-mode="2v2"]'
    assert steps[0]["then"]["expect"]["#m-band"].startswith(data["mixed"]["summaries"]["2v2"]["label"] + " ")
    assert steps[0]["then"]["count"] == {"#m-sessions [data-game]": 2, "#m-sessions [data-live]": 0}
    # 1v1 picked with no 1v1 match: the card says so, no header row
    assert steps[1]["click"] == '#m-list .m-mode [data-mode="1v1"]' and steps[1]["then"]["expect"]["#m-sessions .m-none"] == (
        "No Ranked 1v1 matches yet A Ranked 1v1 match shows here when it ends.")
    assert steps[1]["then"]["expect"]["#m-sessions .ml-thead"] is None
    # Enter on a row opens the old match view (the '#match/N' view of app.js)
    assert steps[-1]["key"] == '#m-sessions [data-game="202"]' and steps[-1]["then"]["calls"] == {"match": [[202]]}
    live = states["live-open"]
    # a live-only row opens its match in the match pane like any row (no details under the row,
    # no tabs); the live-only words
    assert live["pre"] == [{"click": '#m-sessions [data-live="LIVE0001"]'}]
    assert live["count"] == {".ml-detail": 0, "#m-tabs": 0, "#m-live": 1}
    # the side tag takes the scoring side's team colour (identity)
    assert live["attr"]["#m-live-goals li:nth-child(1) .mv-live-side"] == {"class": "mv-live-side mv-blue"}
    assert live["attr"]["#m-live-goals li:nth-child(2) .mv-live-side"] == {"class": "mv-live-side mv-orange"}
    # Older walks the list: the next live-only row (no replay can come), then the replay game after it
    assert live["steps"][0]["then"]["expect"] == {"#m-live #m-result": "Loss 0-3",
                                                  "#m-live-line": "Live stats only. This match has no replay.", "#m-live-goals": None}
    assert live["steps"][1]["then"] == {"calls": {"match": [[201]]}, "count": {"#m-live": 0}}
    # an old answer's voiced note is not read
    assert states["voiced-notes"]["expect"][row % 1].endswith("Ranked 3v3 Replay coming waiting for the file")
    # the list reads no band list; each row's line names its own reference (the engine's highlight), so a
    # list with no band or with two ranks draws the same lines
    # (the two states are drawn: test_session_page_slow.py)
    long_ = states["long"]
    long_data = json.dumps(answer(data, long_, "matches"))
    assert HOSTILE in long_data and "WWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWW" in long_data
    assert long_["steps"][0]["then"]["expect"]["#m-live-goals li:nth-child(1)"].endswith(f"132 km/h assist {HOSTILE}")
    assert states["many"]["count"] == {"#m-sessions [data-game]": 42, "#m-sessions .ml-sess": 6, "#m-sessions .ml-thead": 1}
    # not-counted state and no-lengths state
    nc = states["not-counted"]
    assert nc["expect"]["#m-sessions .ml-sess:nth-of-type(1) .ml-day"] == "Thursday 15 Oct 4 games · 3 wins, 1 loss · 1 not counted · 21:10 to 21:58"
    assert nc["expect"]["#m-sessions .ml-sess:nth-of-type(1) .ml-item:nth-child(3)"] == (
        "2-1 21:30 Casual 3v3 Not counted: Backpost reads Ranked 1v1, 2v2 and 3v3"
    )
    assert nc["count"] == {"#m-sessions .ml-not-counted .ml-badge": 0, "#m-sessions div.ml-not-counted": 1,
                           "#m-sessions button.ml-not-counted": 0}
    nl = states["no-lengths"]
    assert nl["expect"]["#m-sessions .ml-thead"] == "Score Time Playlist Stat that stood out Replay"
    assert nl["count"] == {"#m-sessions [role=columnheader]": 6}
    keeps = states["error-keeps-list"]["steps"]
    assert keeps[0]["then"] == {"expect": {"#m-list-error": failed, "#no-matches": None},
                                "count": {"#m-sessions [data-game]": 6}}
    assert keeps[1]["then"]["expect"] == {"#m-list-error": failed} and keeps[2]["then"]["expect"] == {"#m-list-error": None}
    # the rail beside an open match: the open match marked, the plain note, and nothing of it under 1200 px
    rail = states["rail"]
    assert rail["open"] == "match:201" and rail["attr"]['#rail-list [data-game="201"]'] == {"aria-current": "true"}
    # a rail item ends with its game number or its note (no clip count). No "Score N"
    assert all(v is None for v in rail["min"]["expect"].values()) and rail["min"]["count"]["#rail-list [aria-current=true]"] == 0
    steps = rail["steps"]
    assert all(s.get("wide") for s in steps), "a rail step runs at 1000 px, where the rail is not shown"
    # the two filters stay in step (no search box)
    assert not [s for s in steps if s.get("fill")], steps
    assert steps[0]["then"]["attr"] == {'#m-list .m-mode [data-mode="3v3"]': {"aria-pressed": "true"},
                                        '#m-split .m-mode [data-mode="3v3"]': {"aria-pressed": "true"}}
    assert steps[2]["then"]["calls"] == {"match": [[203]]} and steps[2]["then"]["attr"]['#rail-list [data-game="203"]'] == {"aria-current": "true"}
    # a live item opens its match in the pane and the rail keeps its place (marked); "All matches" goes back to
    # the table
    assert steps[3]["then"]["count"] == {"#m-list": 0, "#m-split": 1, "#m-live": 1, ".ml-detail": 0}
    assert steps[3]["then"]["attr"]['#rail-list [data-live="LIVE0001"]'] == {"aria-current": "true"}
    assert steps[-1]["click"] == "#m-table" and steps[-1]["then"]["count"] == {"#m-list": 1, "#m-split": 0}
    assert states["rail-many"]["inView"] == "#rail-list [aria-current=true]", "the open match is not kept in view"
    assert states["rail-long"]["expect"]["#rail-list .mr-group:nth-of-type(2)"] == f"{HOSTILE} 1W 0L W 12-10 22:10 {HOSTILE} game 1"
    # A picked playlist with no match names it
    assert states["rail-no-hits"]["expect"] == {"#rail-list .m-none": "No Ranked 2v2 matches yet."}
    assert states["rail-error"]["steps"][0]["then"]["expect"] == {"#rail-list-error": failed}
    assert states["rail-error"]["steps"][0]["then"]["count"]["#rail-retry"] == 1
    # no "pts", no "Goals against", no search text anywhere in a Matches state
    assert not re.search(r"\bpts\b|Goals against|Your points|fit the search", " ".join(texts(states))), "banned words"
    assert not re.search(rf"[>{CHEVRON_CHARS}]\s|\d\.\d+%|\bundefined\b|\bNaN\b", " ".join(texts(states)).replace(HOSTILE, "")), (
        "a fixture expects a chevron, a decimal percent or a missing value")
    assert not re.search(r"\bclips?\b|on video", " ".join(texts(states))), "a Matches state expects a clip word"


# --- session order ---
# "on session page move stats per game and tonights games section higher on the page" (the
# clips left the product).
#
# The Session page, top to bottom: the hero and the run's progress as before, then "Stats per game" (#s-stats), then
# "This session's matches" (#s-matches) last (the board's bottom card "Most often above the median" left). The page as
# drawn (tests/ui_render.py) and the smoke fixtures; tools/ui_session_order.mjs drives the built bundle in each state of
# the page (ready, in play, downloading replays, a lost match).
ROOT = Path(__file__).resolve().parents[1]


def test_smoke_fixtures_read_the_board_in_the_new_order():
    states = json.loads((ROOT / "ui" / "smoke" / "session.fixtures.json").read_text(encoding="utf-8"))["states"]
    for name in ("board-two-modes", "board-two-modes-no-best", "board-two-modes-uncoached"):
        flat = states[name]["expect"]["#s-board"]
        assert flat.startswith("This session's matches Newest first") and "Goals against" not in flat, (
            f"{name} reads the board in the old order or with the goals-against grid: {flat[:80]}")
        assert "Most often above" not in flat, f"{name} still shows the bottom card"
    # Compare with, ledger (#s-usual), Stats per game (#s-stats), matches (#s-matches)
    # the smoke reads each card through the one before it (adjacent siblings), so a card out of order fails there
    usual_exp = states["usual"]["expect"]
    assert usual_exp["#s-cmp-l"] == "Compare with"
    order = [k for k in usual_exp if " + " in k]
    assert order == ["#s-cmp + #s-usual .sv-h", "#s-usual + #s-stats .sx-h", "#s-stats + #s-matches .sx-h"], order
    assert [usual_exp[k] for k in order] == ["This session and your usual", "Stats per game",
                                             "This session's matches"], usual_exp
    assert states["usual-sort"]["steps"][0]["click"] == '#s-usual-sort [data-sort="away"]'
    assert states["usual-1v1"]["expect"]["#s-cmp"] is None and states["usual-1v1"]["count"]["#s-usual-table [role=\"columnheader\"]"] == 4
    assert states["games-many"]["count"]["#s-per-game .pgt-th-game"] == 12


def test_session_compare_row_tags_the_own_rank():
    """The Session page's compare row marks the own rank with pg-cmp-own (no .pg-you pill), the way Progress
    does. The session answer names no own rank, so the controller takes it from the progress answer (asked, or read from
    a kept one) while it is unknown; with no own rank known the row draws no own mark (state "usual")."""
    states = _session_states()
    own = states["usual-own"]
    assert own["set"]["progress"]["own_band"] == "champion" and own["set"]["session"] == "@ready_usual"
    assert own["count"]["#s-bands .pg-you"] == 0 and own["count"]["#s-bands .pg-cmp-own"] == 1
    assert own["expect"]['#s-bands [data-band="champion"]'] == "Champion"
    assert own["attr"]['#s-bands [data-band="champion"]'] == {
        "aria-label": "Champion, your rank",
        "title": "Champion, your rank",
    }
    assert "progress" not in states["usual"]["set"]
    assert states["usual"]["count"]["#s-bands .pg-you"] == 0 and states["usual"]["count"]["#s-bands .pg-cmp-own"] == 0
    controller = (REPO / "ui" / "src" / "shell" / "controller.ts").read_text(encoding="utf-8")
    assert "|| !(mode in PG.own))) {\n        ensureBands(mode);" in controller
    assert "const known = (): boolean => !!PG.bandsList[pl] && pl in PG.own;" in controller


def test_a_click_on_the_own_rank_picks_it_by_its_key():
    """On Session a click on the own rank asks the session for that rank by its band key, not null
    (null is the engine's default, the rank above the own one, so the click did nothing)."""
    step = _session_states()["usual-own"]["steps"][0]
    assert step["click"] == '#s-bands [data-band="champion"]'
    assert step["then"]["calls"] == {"session": [[9, "champion"]]}
    session = (REPO / "ui" / "src" / "surfaces" / "Session.tsx").read_text(encoding="utf-8")
    assert "onPick={key => onBand?.(key)}" in session and "key === ownBand ? null" not in session
    controller = (REPO / "ui" / "src" / "shell" / "controller.ts").read_text(encoding="utf-8")
    picker = controller.split("function pickSessionBand")[1].split("\n}\n")[0]
    assert "const next = band || null;" in picker and "PG.own" not in picker
