"""Tests of the Home page."""
import json
import re
from pathlib import Path
from rulings import CHEVRON_CHARS


# --- home ---
# Home: the Setup icon, no replay word, no scroll; the results strip left. The pins on the sources left;
# Home as drawn is checked in test_home_page_slow.py (tests/ui_render.py and tools/ui_home_page.mjs).
# The checks here read the smoke fixtures only (ui/smoke/*.fixtures.json, data the drawn checks use).
ROOT = Path(__file__).resolve().parents[1]


def _read(path):
    return Path(path).read_text(encoding="utf-8")


def test_card_reads_no_note():
    # That the card never shows the replay note is drawn (test_home_page_slow.py test_card_reads_no_note)
    fx = json.loads(_read(ROOT / "ui" / "smoke" / "match-card.fixtures.json"))
    live = {k: v for k, v in fx["states"].items() if v.get("latest") == "live"}
    assert {"live-open", "live-closed", "live-not-available", "live-analysing"} <= set(live)
    for name, st in live.items():
        texts = " ".join(str(v) for v in st["expect"].values() if v)
        assert not re.search(r"\breplay\b", texts, re.I), f"{name} expects a replay word on the card: {texts}"
        assert st["expect"].get("latest-title", None) is None, name


def test_recent_is_one_list():
    # Recent matches is one element, the list of at most five rows. No results strip
    # (it showed the same matches again, and its slots looked clickable and were not). Drawn: test_home_page_slow.py and
    # tools/ui_smoke_home.mjs (the `count` rows below: 1, 5 of 6, 5 of 10 matches).
    fx = json.loads(_read(ROOT / "ui" / "smoke" / "home.fixtures.json"))["states"]
    for name in ("recent-mixed", "recent-long", "recent-one", "home-owner-shape"):
        assert "strip" not in fx[name], name
    assert all(fx[n]["expect"]["#home-strip"] is None for n in ("recent-mixed", "recent-long", "recent-one"))
    assert fx["recent-mixed"]["count"] == {"#home-recent-list": 1, "#home-recent-list > li": 5}
    assert fx["recent-one"]["count"] == {"#home-recent-list": 1, "#home-recent-list > li": 1}
    assert fx["home-owner-shape"]["count"]["#home-recent-list > li"] == 5 and fx["home-owner-shape"]["count"]["#home-strip"] == 0
    # a live-only match with no replay and a long playlist name: its whole label, and the row opens its live details
    one = fx["recent-one"]
    assert one["expect"]["#home-recent-list > :nth-child(1)"] == "21:05 W 4-1 Rumble Spring Cup Heatseeker Weekend Invitational 3v3"
    assert one["steps"][0]["then"] == {"page": "matches", "liveOpen": "T159LIVE001"}


def test_empty_home_says_one_sentence():
    # An empty Home says what shows and when, in one sentence on the match card; the Last
    # session card leaves the rail, so no second hint shows. No order to the player.
    fx = json.loads(_read(ROOT / "ui" / "smoke" / "home.fixtures.json"))["states"]
    empty = fx["session-empty-home"]
    # a real empty Home: no latest match, no session and no match list (so no Recent matches card either)
    assert empty["set"]["matches"]["sessions"] == [] and empty["set"]["latest_report"]["latest"] is None
    assert empty["hostHidden"] is True and empty["expect"]["#home-session"] is None and empty["expect"]["#home-recent"] is None
    # and while the session answer is on its way: no loading card that leaves a moment later
    loading = fx["session-empty-home-loading"]
    assert loading["pending"] == ["sessions"] and loading["set"]["latest_report"]["latest"] is None
    assert loading["hostHidden"] is True and loading["expect"]["#home-session"] is None
    # The sentence is pinned in the fixture rows the slow tests draw; Home and the match card say the same one
    card = json.loads(_read(ROOT / "ui" / "smoke" / "match-card.fixtures.json"))["states"]["no-match"]["expect"]
    assert empty["expect"]["#latest-empty"] == card["latest-empty"] == loading["expect"]["#latest-empty"]
    # a match but no session yet: the card keeps its hint (the Home is not empty)
    assert fx["session-none"]["expect"]["#home-session-body"] == "Last session Shows up when you close Rocket League."


# --- home surfaces ---
# The rest of Home (Setup card, Last session card, Recent matches) is three React surfaces. Their states are rows
# of ui/smoke/home.fixtures.json, drawn by test_home_page_slow.py and the gate's ui smoke (tools/ui_smoke_home.mjs).
REPO = Path(__file__).resolve().parents[1]


def read(path):
    data = path.read_bytes()
    assert b"\r" not in data, f"{path.relative_to(REPO)} has CR line endings"
    return data.decode("utf-8")


def test_fixtures_cover_every_old_home_state():
    spec = json.loads(read(REPO / "ui" / "smoke" / "home.fixtures.json"))
    states = spec["states"]
    assert all(st.get("part") in ("setup", "session", "recent") for st in states.values())
    need = (
        # Status card: every engine state, the setup rows (no clip capture row), the first run's pick line
        "setup-loading", "setup-watching", "setup-in-match", "setup-voiced", "setup-starting", "setup-restarting",
        "setup-paused", "setup-rl-closed", "setup-crashed", "setup-locked", "setup-config-field", "setup-config-other", "setup-other-state",
        "setup-attention", "setup-off", "setup-check-problem",
        "first-run", "first-run-pick-account", "first-run-has-account", "first-run-roster-fails",
        # Last session card
        "session-loading", "session-none", "session-only-empty-runs", "session-error", "session-list-error",
        "session-call-fails", "session-detail-call-fails",
        "session-full", "session-plain", "session-no-result", "session-long", "session-empty-home", "session-empty-home-loading",
        # Recent matches
        "recent-loading", "recent-none", "recent-error", "recent-mixed", "recent-voiced", "recent-one", "recent-long")
    assert not [n for n in need if n not in states], f"home.fixtures.json lacks {[n for n in need if n not in states]}"
    # the behaviour rows: each click and what it must do
    # No Pause or Resume watching button; the fault buttons keep their call
    for name in ("setup-loading", "setup-watching", "setup-rl-closed", "setup-starting", "setup-restarting", "setup-paused"):
        assert states[name]["expect"]["#engine-action"] is None, name
        assert "then" not in states[name] and "steps" not in states[name], name
    for name in ("setup-watching", "setup-rl-closed", "setup-paused"):
        assert states[name]["calls"] == {"pause": [], "resume": []}, name
    assert "Pause watching" not in read(REPO / "ui" / "smoke" / "home.fixtures.json")
    assert "Resume watching" not in read(REPO / "ui" / "smoke" / "home.fixtures.json")
    assert states["setup-crashed"]["then"]["calls"] == {"restart": [[]]}
    assert states["setup-locked"]["then"]["calls"] == {"restart": [[]]}
    assert states["setup-config-other"]["then"]["calls"] == {"restart": [[]]}
    # A line naming a key whose Settings row left reads the settings text words, with Retry
    assert states["setup-config-field"]["then"]["calls"] == {"restart": [[]]}
    # No Got it and no start-with-Windows switch on Home; the first run ends by itself once an
    # account is set (one first_run_done call), never on a roster that did not answer
    assert states["first-run"]["expect"]["#fr-done"] is None and states["first-run"]["expect"]["#fr-startup"] is None
    assert states["first-run"]["calls"] == {"set_startup": [], "first_run_done": []}
    assert states["first-run-has-account"]["calls"] == {"first_run_done": [[]]}
    assert states["first-run-roster-fails"]["calls"] == {"first_run_done": []}
    # A first start with no account: one pick line that opens Setup; with an account, none
    pick = states["first-run-pick-account"]
    assert pick["expect"]["#fr-account"] == "Pick your account on Setup" and pick["then"] == {"page": "setup"}
    assert pick["steps"] == [{"click": "#fr-account-open"}]
    assert states["first-run-has-account"]["expect"]["#fr-account"] is None
    for name, st in states.items():  # no state expects Got it
        for blk in (st, st.get("then") or {}):
            exp = blk.get("expect") or {}
            assert not any("Got it" in str(v) for v in exp.values() if v), name
            assert "#fr-done" not in (blk.get("disabled") or {}), name
    # Row 2 & 3: a missing replay folder is quiet ("None yet", tone off) on Home, unreadable stays a warning;
    # "Open setup" appears when a row shows a problem or warning and opens Setup.
    assert states["setup-replays-missing-quiet"]["expect"]["#su-replays"] == "Replays None yet"
    assert states["setup-replays-missing-quiet"]["tone"]["#su-replays"] == "off"
    assert states["setup-check-problem"]["expect"]["#home-setup-open"] == "Open setup"
    assert states["setup-check-problem"]["then"] == {"page": "setup"}
    assert states["session-full"]["then"] == {"page": "session", "calls": {"session": [[9]]}}
    # the three clicks of Recent matches are one state (the card they start from is the same): a game row opens its
    # match, a live row opens Matches with its details, "All matches" opens the list
    walked = [s["then"] for s in states["recent-mixed"]["steps"] if s["then"].get("page") == "matches"]
    assert walked == [{"page": "matches", "calls": {"match": [[201]]}}, {"page": "matches", "liveOpen": "T22LIVE0001"},
                      {"page": "matches", "shown": "#m-list"}], walked
    # fix round: a failed load never reads as "no session yet", and no Setup row is a mark without a word
    failed = "Last session Couldn't load the last session. It tries again in a moment."
    for name in ("session-error", "session-list-error", "session-detail-call-fails"):  # "session-call-fails" is drawn
        assert states[name]["expect"]["#home-session-body"] == failed, name
    # "session-none" is drawn: test_home_page_slow.py
    assert states["session-only-empty-runs"]["expect"]["#home-session-body"] == "Last session Shows up when you close Rocket League."
    rows = {"#su-epic": "Epic", "#su-replays": "Replays", "#su-updates": "Updates"}
    for name, st in states.items():
        for sel, label in rows.items():
            text = (st.get("expect") or {}).get(sel)
            assert text is None or len(text) > len(label) + 1, f"{name}: {sel} reads {text!r}, a mark with no word"
    # Home shows a setup row only when it needs the player (warn or
    # problem); the rows that are off stay on the Setup page
    assert states["setup-off"]["expect"]["#su-updates"] is None and states["setup-off"]["hostHidden"] is True
    assert states["setup-attention"]["tone"] == {"#su-replays": "warn", "#su-updates": "warn"}
    for name in ("recent-loading", "recent-none", "recent-error"):
        assert states[name]["hostHidden"] is True and states[name]["expect"] == {"#home-recent": None}
    # at most five rows, the sixth never shows; the longest strings are in the long states
    assert states["recent-mixed"]["expect"]["#home-recent-list > :nth-child(6)"] is None
    longest = json.dumps(spec["matches_long"]) + json.dumps(spec["session_long"]) + json.dumps(spec["replays_ok"])
    # The 32-W string lived in a coach headline of a long row (gone); the longest name now is the Epic display name
    assert "xX_The_Longest_Epic_Display_Name_Ever_Allowed_Xx" in longest and "Supersonic Legend" in longest
    # plain words in every expected text: no chevron, whole percents
    texts = " ".join(str(v) for st in states.values() for blk in (st, st.get("then") or {})
                     for v in (blk.get("expect") or {}).values() if v)
    assert not re.search(rf"[>{CHEVRON_CHARS}]|\d\.\d+%", texts), "a fixture expects a chevron or a decimal percent"


# --- Home leads with stats; the status card shows only for a fault. The
# drawn checks of these rows: tools/ui_smoke_home.mjs (the gate's ui smoke) and test_home_page_slow.py.
CALM = ("setup-loading", "setup-watching", "setup-rl-closed", "setup-in-match", "setup-voiced", "setup-starting",
        "setup-paused", "setup-disk-ok", "setup-off", "first-run-has-account")  # the Steam states left
FAULTS = {  # state -> the selector of its line in the card, and the card's heading
    "setup-crashed": ("#status-rows", "Backpost stopped"), "setup-locked": ("#status-rows", None),
    "setup-config-field": ("#status-rows", None), "setup-config-other": ("#status-rows", None),
    "setup-db-damaged": ("#status-rows", None), "setup-schema-newer": ("#status-rows", None),
    "setup-schema-backup-failed": ("#status-rows", None), "setup-restarting": ("#status-rows", None),
    "setup-db-damaged-no-backup": ("#status-rows", None), "setup-schema-newer-update": ("#status-rows", None),
    "setup-db-locked": ("#status-rows", None), "setup-db-full": ("#status-rows", None),
    "setup-db-not-opened": ("#status-rows", None),
    "setup-steam-only": ("#home-steam-only", "Epic Games version only"),
    "setup-other-state": ("#status-rows", None), "setup-low-disk": ("#disk-row", "Low disk space"),
    "setup-attention": ("#su-replays", "Replays"),
    "setup-check-problem": ("#su-check-stats_api", None), "first-run": ("#first-run", None),
    "first-run-pick-account": ("#fr-account", "Pick your account on Setup")}


def _home_states():
    return json.loads(read(REPO / "ui" / "smoke" / "home.fixtures.json"))["states"]


def test_no_status_card_when_all_is_well():
    """Watching (Rocket League closed or in a match), starting, the short pause, before the first status answer, low
    disk off, Epic signed in, and a first run whose account is set: the status card is not drawn and its host leaves
    the rail, so Last session leads the rail."""
    states = _home_states()
    for name in CALM:
        st = states[name]
        assert st["expect"].get("#status-card", "missing") is None, (name, st["expect"])
        assert st.get("hostHidden") is True, name
        assert st["expect"].get("#engine-action", None) is None, name
    owner = states["home-owner-shape"]
    assert owner["set"]["status"] == "@watching" and owner["count"]["#status-card"] == 0, owner["count"]


def test_status_card_for_each_fault_state():
    """Each state that needs the player draws the card with that state's line: every engine stop state (crashed,
    locked, config_error, the three database states), restarting, a state the build does not know, low disk, a Setup
    row or check that needs the player (Epic signed out, no folder, an update ready, a check at problem) and the first
    run's account pick. The engine's fault shows once on Home: no Home error bar beside the card."""
    states = _home_states()
    for name, (sel, head) in FAULTS.items():
        st = states[name]
        assert not st.get("hostHidden"), name
        assert st["expect"].get(sel), (name, sel, st["expect"])
        if head:
            assert st["expect"].get("#status-card .hm-h") == head or st["expect"].get(sel, "").startswith(head), (name, head)
    engine = {"crashed": "Restart", "locked": "Retry", "config-field": "Retry", "config-other": "Retry"}
    for short, button in engine.items():
        assert states[f"setup-{short}"]["expect"]["#engine-action"] == button, short
    for name in ("setup-crashed", "setup-locked") + DB_STOPS:
        assert states[name]["expect"][".mbars[data-bars=home] .mbar"] is None, name
        assert states[name]["tone"]["#status-rows > :nth-child(1)"] == "problem", name
    # The stopped state's words
    assert states["setup-crashed"]["expect"]["#status-rows"].endswith("Matches you play now are not counted. Press Restart.")


# Every database stop state, its one action and the bridge call that action makes (the drawn check of these
# rows: tools/ui_smoke_home.mjs, the gate's ui smoke)
DB_STOPS = ("setup-db-damaged", "setup-db-damaged-no-backup", "setup-schema-newer", "setup-schema-newer-update",
            "setup-schema-backup-failed", "setup-db-locked", "setup-db-full", "setup-db-not-opened")
DB_ACTION = {"setup-db-damaged": ("Open the backup folder", "open_folder", [["backup"]]),
             "setup-db-damaged-no-backup": ("Open the data folder", "open_folder", [["data"]]),
             "setup-schema-newer": ("Open the data folder", "open_folder", [["data"]]),
             "setup-schema-newer-update": ("Update now", "restart_to_update", [[]]),
             "setup-schema-backup-failed": ("Try again", "restart", [[]]),
             "setup-db-locked": ("Try again", "restart", [[]]), "setup-db-full": ("Try again", "restart", [[]]),
             "setup-db-not-opened": ("Try again", "restart", [[]])}


def test_every_database_stop_state_has_plain_words_and_one_action():
    states = _home_states()
    assert set(DB_ACTION) == set(DB_STOPS)
    engine_states = {states[n]["merge"]["status"]["state"] for n in DB_STOPS}
    assert engine_states == {"database_error", "schema_newer", "schema_backup_failed", "database_unavailable"}
    for name, (button, call, args) in DB_ACTION.items():
        st = states[name]
        text = st["expect"]["#status-rows"]
        assert st["expect"]["#engine-action"] == button, name
        assert text.count(button) == 1, (name, text)  # one action, named once
        # plain words: no engine line, no path, no exception text, no "watching"
        assert not re.search(r"database:|[A-Z]:\\|Error|v\d|watching", text, re.I), (name, text)
        assert st["steps"] == [{"click": "#engine-action"}], name
        assert st["then"]["calls"][call] == args, name
        # no action deletes, resets or overwrites: the only calls are open_folder, restart and restart_to_update
        assert set(st["then"]["calls"]) <= {"open_folder", "restart", "restart_to_update"}, name
    # Default: a fix that needs the owner says the app made no change
    for name in DB_STOPS:
        assert "made no change" in states[name]["expect"]["#status-rows"], name


def test_steam_only_home_shows_the_epic_only_sentence():
    """On a PC with Steam only, Home showed only 'Rocket League Problem'. Now the card is Setup's
    Epic-only sentence (the engine's check text, backpost/steam.py) and the Epic sign-in row is gone."""
    from backpost import steam
    states = _home_states()
    for name in ("setup-steam-only", "setup-steam-only-status"):
        st = states[name]
        assert st["expect"]["#home-steam-only"] == f"Epic Games version only {steam.EPIC_ONLY_TEXT}", name
        assert st["expect"]["#su-epic"] is None and st["tone"]["#home-steam-only"] == "problem", name
        # The engine's state stays "watching" on a Steam-only PC; the chip says the card's heading
        assert st["set"]["status"] == "@watching" and st["merge"]["status"] == {"steam_only": True}, name
        assert st["expect"]["#tab-status"] == "Epic Games version only", name
    only = states["setup-steam-only"]["expect"]
    assert only["#status-card .hm-h"] == "Epic Games version only"
    assert only["#home-steam-only .hs-detail"] == steam.EPIC_ONLY_TEXT
    assert only["#su-check-rl_install"] is None
    assert states["setup-steam-only"]["set"]["checks"]["items"][0]["text"] == steam.EPIC_ONLY_TEXT
    words = read(REPO / "ui" / "src" / "shell" / "words.ts")
    assert "export const EPIC_ONLY_TEXT = `${APP_NAME} works with the Epic Games version of Rocket League only.`;" in words
    assert "export const EPIC_ONLY_TITLE = 'Epic Games version only';" in words
